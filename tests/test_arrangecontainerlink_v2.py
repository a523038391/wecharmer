"""已排柜全链路 v2 离线测试，不创建真实单据。"""
import json
import unittest
from unittest.mock import patch

import requests

from lib.container.arrangecontainerlink_v2 import ArrangeContainerLinkv2
from lib.firstleg.containerbill import ContainerBill


def response(items, status=200, **changes):
    resp = requests.Response()
    resp.status_code = 200
    resp._content = json.dumps({"status": status, "result": {"items": items, **changes}}).encode()
    return resp


class ArrangeContainerLinkv2Tests(unittest.TestCase):
    def setUp(self):
        module = "lib.container.arrangecontainerlink_v2."
        self.arrange = self.enterContext(patch(module + "ArrangeContainerBillv2")).return_value
        self.loading = self.enterContext(patch(module + "LoadingAdvice")).return_value
        self.api = self.enterContext(patch(module + "ArrangeContainerBillv2_Api")).return_value
        self.api.confirmshipment_alreadycontainer.return_value = response([])
        self.container = self.enterContext(patch(module + "ContainerBill")).return_value
        self.loading.query_loadingadvice.return_value = response([{"id": 40, "loadingAdviceBillCode": "LOAD-40"}])
        self.loading.loadingadvice_arrangecontainerbill.return_value = response([])
        self.api.page_deliverybill.return_value = response([{"id": 51}])
        self.arrange.create_arrangecontainer_supplier_v2_link.return_value = {
            "id": 20, "arrangecontainercode": "ALREADY-20"}
        self.container.create_containerbill_link.return_value = {"containerBillid": 30, "containerBillCode": "CT-30"}

    def continue_existing(self):
        return ArrangeContainerLinkv2().arrangecontainer_by_bill_v2_link(
            {}, 20, "ALREADY-20", 129, "工厂虚拟仓", 303, "李朋", 3)

    def test_supplier_entry_reuses_v2_and_returns_container_result(self):
        result = ArrangeContainerLinkv2().arrangecontainer_inspection_supplier_v2_link(
            {}, 161, "LIPENG", 129, "工厂虚拟仓", 5, 303, "李朋", 304,
            "B101-003", "2026-08", "2027-03-20", 920, 29,
            targetWarehouseId=189, targetWarehouseName="美西LA01仓")
        self.arrange.create_arrangecontainer_supplier_v2_link.assert_called_once_with(
            {}, 161, "LIPENG", 129, 5, 303, "李朋", 304,
            "B101-003", "2026-08", "2027-03-20", 920, 29,
            targetWarehouseId=189, targetWarehouseName="美西LA01仓")
        self.loading.arrangecontainer_loadingadvice_link.assert_not_called()

        self.loading.create_loadingadvice.assert_not_called()
        self.loading.loadingadvice_arrangecontainerbill.assert_not_called()
        self.api.confirmshipment_alreadycontainer.assert_called_once_with({}, 40)
        self.container.create_containerbill_link.assert_called_once_with(
            {}, [], 502, 303, "李朋", 2, deliveryBillIds=[51])
        self.assertEqual(result, {"containerBillid": 30, "containerBillCode": "CT-30",
                                  "alreadyContainerBillId": 20, "alreadyContainerBillCode": "ALREADY-20"})

    def test_existing_bill_reads_all_pages_without_recreating_procurement(self):
        self.api.page_deliverybill.side_effect = [
            response([{"id": 51}], hasNextPages=True),
            response([{"id": 52}], hasNextPages=False)]
        self.continue_existing()
        self.arrange.create_arrangecontainer_supplier_v2_link.assert_not_called()
        queries = [call.args[1] for call in self.api.page_deliverybill.call_args_list]
        self.assertEqual([query["pageIndex"] for query in queries], [1, 2])
        self.assertTrue(all(query["loadingAdviceBillCode"] == "LOAD-40" for query in queries))
        self.assertTrue(all("bookingBillCode" not in query and "stockUpBillStatuses" not in query for query in queries))
        self.assertEqual(self.container.create_containerbill_link.call_args.kwargs["deliveryBillIds"], [51, 52])

    def test_missing_delivery_stops_container_creation(self):
        self.api.page_deliverybill.return_value = response([])
        with self.assertRaisesRegex(ValueError, "ALREADY-20.*未查询到出货单"):
            self.continue_existing()
        self.container.create_containerbill_link.assert_not_called()

    def test_missing_loading_advice_stops_without_creating_one(self):
        self.loading.query_loadingadvice.return_value = response([])
        with self.assertRaisesRegex(ValueError, "ALREADY-20.*未查询到装柜通知"):
            self.continue_existing()
        self.loading.create_loadingadvice.assert_not_called()
        self.loading.loadingadvice_arrangecontainerbill.assert_not_called()
        self.api.page_deliverybill.assert_not_called()

    def test_shipment_failure_stops_container_creation(self):
        self.api.confirmshipment_alreadycontainer.return_value = response([], status=1002)
        with self.assertRaisesRegex(ValueError, "装柜通知 40 确认发货失败"):
            self.continue_existing()
        self.api.confirmshipment_alreadycontainer.assert_called_once_with({}, 40)
        self.api.page_deliverybill.assert_not_called()
        self.container.create_containerbill_link.assert_not_called()

    def test_failed_delivery_query_stops_container_creation(self):
        self.api.page_deliverybill.return_value = response([], status=1002)
        with self.assertRaisesRegex(ValueError, "查询已排柜出货单失败"):
            self.continue_existing()
        self.container.create_containerbill_link.assert_not_called()

    def test_failed_arrange_creation_stops_loading(self):
        self.arrange.create_arrangecontainer_supplier_v2_link.side_effect = ValueError("创建已排柜失败")
        with self.assertRaisesRegex(ValueError, "创建已排柜失败"):
            ArrangeContainerLinkv2().arrangecontainer_inspection_supplier_v2_link(
                {}, 161, "LIPENG", 129, "工厂虚拟仓", 5, 303, "李朋", 303,
                "B101-003", "2026-08", "2027-03-20", 920, 29)
        self.loading.arrangecontainer_loadingadvice_link.assert_not_called()

class ContainerBillDeliveryIdsTests(unittest.TestCase):
    def contract_response(self, result=None, status=200, errorMessage=None):
        resp = requests.Response()
        resp.status_code = 200
        resp._content = json.dumps({"status": status, "result": result, "errorMessage": errorMessage},
                                   ensure_ascii=False).encode()
        resp.encoding = "utf-8"
        return resp

    def prepare_contract(self):
        api = self.enterContext(patch("lib.firstleg.containerbill.ContainerBillv2_Api")).return_value
        api.refresh_clearance_batch.return_value = self.contract_response()
        self.enterContext(patch.object(ContainerBill, "create_containerbill", return_value=self.contract_response(
            {"id": 1923, "containerBillCode": "HG-1923"})))
        dimension = {"supplierId": 920, "supplierName": "供应商", "companyId": 29,
                     "companyName": "采购主体", "overseasReceiverId": 1, "overseasReceiver": "收货人"}
        self.enterContext(patch.object(ContainerBill, "get_declaration_contract", return_value=self.contract_response(
            {"companyAndSupplierList": [dimension]})))
        contract = self.enterContext(patch.object(ContainerBill, "create_declaration_contract"))
        discount = self.enterContext(patch.object(ContainerBill, "create_declarationdiscount",
                                                return_value=self.contract_response()))
        export = self.enterContext(patch.object(ContainerBill, "get_conservancy_export_date",
                                              side_effect=ValueError("进入出口日期")))
        return contract, discount, export

    def test_contract_retry_failure_stops_before_export(self):
        contract, discount, export = self.prepare_contract()
        contract.side_effect = [
            self.contract_response(status=1002, errorMessage="未获取到2026-12的报关折扣配置，请检查"),
            self.contract_response(status=400, errorMessage="Object reference not set to an instance of an object.")]
        with self.assertRaisesRegex(ValueError, "货柜 1923.*生成报关合同失败.*Object reference"):
            ContainerBill().create_containerbill_link({}, [], 502, 303, "李朋", 3, deliveryBillIds=[51])
        discount.assert_called_once()
        self.assertEqual(contract.call_count, 2)
        export.assert_not_called()
        payload = contract.call_args.args[1]
        self.assertNotIn("currency", payload)
        self.assertNotIn("isPurchaseOrderUnitPrice", payload)
        detail = payload["getGenerateContractDimensionDto"]["companyAndSupplierList"][0]
        self.assertEqual(detail["declarationCurrency"], "USD")
        self.assertEqual(detail["preDeclarationCurrency"], "USD")
        self.assertEqual(detail["purchaseOrderId"], 0)

    def test_contract_payload_matches_page_request(self):
        contract, discount, export = self.prepare_contract()
        contract.return_value = self.contract_response()
        detail = {
            "supplierId": 920, "supplierName": "浙江酷普家居有限公司",
            "isOriginalCurrencyComputeDeclarePrice": True, "declarationCurrency": "USD",
            "companyId": 29, "companyName": "浙江酷普家居有限公司",
            "overseasReceiverId": 43, "overseasReceiver": "Inter",
            "customsDeclarationSubId": 2, "customsDeclarationSubName": "微诚",
            "contractGroupTag": 1, "purchaseOrderId": 0, "preDeclarationCurrency": "USD"
        }
        with patch.object(ContainerBill, "get_declaration_contract", return_value=self.contract_response(
                {"companyAndSupplierList": [detail]})):
            with self.assertRaisesRegex(ValueError, "进入出口日期"):
                ContainerBill().create_containerbill_link({}, [], 502, 303, "李朋", 2, deliveryBillIds=[51])
        contract.assert_called_once_with({}, {
            "containerBillId": 1923, "dimensionType": 2,
            "getGenerateContractDimensionDto": {"companyAndSupplierList": [detail]}})
        discount.assert_not_called()

    def test_other_contract_errors_do_not_create_discount_or_continue(self):
        contract, discount, export = self.prepare_contract()
        contract.return_value = self.contract_response(status=400, errorMessage="合同生成异常")
        with self.assertRaisesRegex(ValueError, "生成报关合同失败.*合同生成异常"):
            ContainerBill().create_containerbill_link({}, [], 502, 303, "李朋", 3, deliveryBillIds=[51])
        contract.assert_called_once()
        discount.assert_not_called()
        export.assert_not_called()

    def test_contract_retry_success_continues_to_export(self):
        contract, discount, export = self.prepare_contract()
        contract.side_effect = [self.contract_response(status=1002, errorMessage="未获取到报关折扣配置"),
                                self.contract_response()]
        with self.assertRaisesRegex(ValueError, "进入出口日期"):
            ContainerBill().create_containerbill_link({}, [], 502, 303, "李朋", 3, deliveryBillIds=[51])
        discount.assert_called_once()
        export.assert_called_once_with({}, 1923)

    def test_export_save_failure_stops_remaining_customs_steps(self):
        contract, discount, export = self.prepare_contract()
        contract.return_value = self.contract_response()
        export.side_effect = None
        export.return_value = self.contract_response([{"id": 60, "contractNo": "CONTRACT-60"}])
        with patch.object(ContainerBill, "create_conservancy_export_date", return_value=self.contract_response(
                status=1002, errorMessage="保存失败")), patch.object(ContainerBill, "get_conservancy_declaration") as declaration:
            with self.assertRaisesRegex(ValueError, "货柜 1923 保存出口日期失败"):
                ContainerBill().create_containerbill_link({}, [], 502, 303, "李朋", 2, deliveryBillIds=[51])
            declaration.assert_not_called()

    def prepare_clearance(self):
        contract, discount, export = self.prepare_contract()
        contract.return_value = self.contract_response()
        export.side_effect = None
        export.return_value = self.contract_response([{"id": 60, "contractNo": "CONTRACT-60"}])
        self.enterContext(patch.object(ContainerBill, "create_conservancy_export_date", return_value=self.contract_response()))
        self.enterContext(patch.object(ContainerBill, "get_conservancy_declaration",
                                      return_value=self.contract_response([{"id": 60}])))
        self.enterContext(patch.object(ContainerBill, "create_conservancy_declaration", return_value=self.contract_response()))

    def test_tax_refresh_failure_stops_clearance_and_fees(self):
        self.prepare_clearance()
        with patch("lib.firstleg.containerbill.ContainerBillv2_Api") as api, patch.object(
                ContainerBill, "conservancy_clearance_batch") as clearance:
            api.return_value.refresh_clearance_batch.return_value = self.contract_response(
                status=1002, errorMessage="税率配置缺失")
            with self.assertRaisesRegex(ValueError, "刷新暂估清关税率失败"):
                ContainerBill().create_containerbill_link({}, [], 502, 303, "李朋", 2, deliveryBillIds=[51])
            api.return_value.refresh_clearance_batch.assert_called_once_with({}, 1923, 1)
            clearance.assert_not_called()

    def test_refreshes_estimated_and_settlement_rates_before_saving(self):
        self.prepare_clearance()
        with patch("lib.firstleg.containerbill.ContainerBillv2_Api") as api, patch.object(
                ContainerBill, "conservancy_clearance_batch", return_value=self.contract_response()) as clearance, patch.object(
                ContainerBill, "create_conservancy_estimated_batch", return_value=self.contract_response()) as estimated, patch.object(
                ContainerBill, "create_conservancy_settlement_batch", return_value=self.contract_response()) as settlement:
            api.return_value.refresh_clearance_batch.return_value = self.contract_response()
            order = unittest.mock.Mock()
            order.attach_mock(api.return_value.refresh_clearance_batch, "refresh")
            order.attach_mock(clearance, "clearance")
            order.attach_mock(estimated, "estimated")
            order.attach_mock(settlement, "settlement")
            ContainerBill().create_containerbill_link({}, [], 502, 303, "李朋", 2, deliveryBillIds=[51])
            self.assertEqual([call[0] for call in order.mock_calls],
                             ["refresh", "clearance", "estimated", "refresh", "settlement"])
            self.assertEqual([call.args[2] for call in api.return_value.refresh_clearance_batch.call_args_list], [1, 2])
            clearance.assert_called_once_with({}, 1923, {
                "currency": "CNY", "amount": 138000, "clearanceApportionmentMethod": 4})

    def test_explicit_delivery_ids_skip_legacy_query(self):
        with patch("lib.firstleg.containerbill.DeliveryBill") as delivery, patch.object(
                ContainerBill, "create_containerbill", side_effect=ValueError("已进入创建货柜")) as create:
            with self.assertRaisesRegex(ValueError, "已进入创建货柜"):
                ContainerBill().create_containerbill_link(
                    {}, [], 502, 303, "李朋", 3, deliveryBillIds=[51, 52])
            delivery.assert_not_called()
            create.assert_called_once_with({}, 502, 303, "李朋", [51, 52])

    def test_original_source_code_entry_still_queries_delivery(self):
        with patch("lib.firstleg.containerbill.DeliveryBill") as delivery, patch.object(
                ContainerBill, "create_containerbill", side_effect=ValueError("已进入创建货柜")) as create:
            delivery.return_value.query_deliverybill.return_value = response([{"id": 51}])
            with self.assertRaisesRegex(ValueError, "已进入创建货柜"):
                ContainerBill().create_containerbill_link({}, ["STOCK-1"], 502, 303, "李朋", 3)
            delivery.return_value.query_deliverybill.assert_called_once()
            create.assert_called_once_with({}, 502, 303, "李朋", [51])

