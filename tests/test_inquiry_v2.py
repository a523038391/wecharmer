"""海运询价 v2 离线测试，不创建真实业务单据。"""
import json
import unittest
from unittest.mock import Mock, patch

import requests

from lib.container.inquiry_v2 import Inquiryv2


def response(result=None, status=200):
    resp = requests.Response()
    resp.status_code = 200
    resp._content = json.dumps({"status": status, "result": result}).encode()
    return resp


class Inquiryv2Tests(unittest.TestCase):
    def setUp(self):
        module = "lib.container.inquiry_v2."
        self.full_link = self.enterContext(patch(module + "ArrangeContainerLinkv2")).return_value
        self.booking = self.enterContext(patch(module + "Inquiryv2_Api")).return_value
        self.full_link.arrangecontainer_inspection_supplier_v2_link.return_value = {
            "containerBillid": 30, "containerBillCode": "HG-30",
            "alreadyContainerBillId": 20, "alreadyContainerBillCode": "ALREADY-20"}
        self.booking.page_bookingcontainer.return_value = response({"items": [
            {"id": 40, "bookingContainerCode": "DG-40", "vouchingClerkId": 303,
             "vouchingClerkName": "李朋", "ladingNo": "LADING-1", "locationWarehouseId": 189}]})
        self.booking.create_inquiry.return_value = response()
        self.booking.page_inquiry.return_value = response({"items": [
            {"id": 50, "inquiryBillCode": "XJ-50", "bookingContainerBillId": 40}]})
        self.booking.inquiry_review.return_value = response()

    def run_full(self):
        return Inquiryv2().create_inquiry_supplier_v2_link(
            {}, 161, "LIPENG", 129, "工厂虚拟仓", 5, 303, "李朋", 303,
            "B101-003", "2026-08", "2027-03-20", 920, 29,
            targetWarehouseId=189, targetWarehouseName="美西LA01仓")

    def run_existing(self):
        return Inquiryv2().create_inquiry_by_arrangecontainer_v2_link({}, 20, "ALREADY-20")

    def test_full_link_finishes_customs_before_inquiry(self):
        order = Mock()
        order.attach_mock(self.full_link, "full_link")
        order.attach_mock(self.booking, "booking")
        result = self.run_full()
        self.assertEqual([call[0] for call in order.mock_calls], [
            "full_link.arrangecontainer_inspection_supplier_v2_link", "booking.page_bookingcontainer",
            "booking.create_inquiry", "booking.page_inquiry", "booking.inquiry_review"])
        self.assertEqual(result["containerBillid"], 30)
        self.assertEqual(result["inquiries"][0]["id"], 50)
        self.booking.inquiry_review.assert_called_once_with(50, {})
        payload = self.booking.create_inquiry.call_args.args[1]
        self.assertEqual(payload["bookingContainerBillId"], 40)
        self.assertEqual(payload["bookingContainerBillCode"], "DG-40")
        self.assertEqual(payload["ladingNo"], "LADING-1")
        self.assertEqual(len(payload["quoteInfoList"][0]["feesList"]), 5)

    def test_customs_failure_prevents_inquiry(self):
        self.full_link.arrangecontainer_inspection_supplier_v2_link.side_effect = ValueError("生成报关合同失败")
        with self.assertRaisesRegex(ValueError, "生成报关合同失败"):
            self.run_full()
        self.booking.page_bookingcontainer.assert_not_called()
        self.booking.create_inquiry.assert_not_called()

    def test_existing_bill_does_not_repeat_full_link(self):
        self.run_existing()
        self.full_link.arrangecontainer_inspection_supplier_v2_link.assert_not_called()
        self.booking.page_bookingcontainer.assert_called_once_with({}, {
            "sourceBillCodes": ["ALREADY-20"], "isFuzzyQuery": False, "pageIndex": 1, "pageSize": 100})

    def test_missing_booking_stops_creation(self):
        self.booking.page_bookingcontainer.return_value = response({"items": []})
        with self.assertRaisesRegex(ValueError, "ALREADY-20.*未查询到订柜单"):
            self.run_existing()
        self.booking.create_inquiry.assert_not_called()

    def test_creation_failure_prevents_query_and_review(self):
        self.booking.create_inquiry.return_value = response(status=1002)
        with self.assertRaisesRegex(ValueError, "创建海运订舱询价单失败"):
            self.run_existing()
        self.booking.page_inquiry.assert_not_called()
        self.booking.inquiry_review.assert_not_called()

    def test_only_matching_inquiry_is_reviewed_across_pages(self):
        self.booking.page_inquiry.side_effect = [
            response({"items": [{"id": 51, "bookingContainerBillId": 41}], "hasNextPages": True}),
            response({"items": [{"id": 50, "inquiryBillCode": "XJ-50", "bookingContainerBillId": "40"}]})]
        self.run_existing()
        self.assertEqual(self.booking.page_inquiry.call_count, 2)
        self.booking.inquiry_review.assert_called_once_with(50, {})

    def test_missing_inquiry_prevents_review(self):
        self.booking.page_inquiry.return_value = response({"items": []})
        with self.assertRaisesRegex(ValueError, "DG-40.*未查询到结果"):
            self.run_existing()
        self.booking.inquiry_review.assert_not_called()
