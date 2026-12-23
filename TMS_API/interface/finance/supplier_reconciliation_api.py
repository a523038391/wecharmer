import requests

from TMS_API.conf.baseconfig import get_tms_base_url


class SupplierReconciliation_Api:
    @staticmethod
    def _get_first_settlement(headers, action, serviceOrderCode, pageIndex):
        return requests.get(
            f"{get_tms_base_url()}/api/finance/supplierreconciliation/{action}",
            headers=headers,
            params={"serviceOrderCode": serviceOrderCode, "sourceType": "first", "pageIndex": pageIndex, "pageSize": 50},
            timeout=20,
            allow_redirects=False,
        )

    @staticmethod
    def get_first_sources(headers, serviceOrderCode, pageIndex):
        """按服务单号读取首次结算待入账来源。"""
        return SupplierReconciliation_Api._get_first_settlement(headers, "sources", serviceOrderCode, pageIndex)

    @staticmethod
    def get_first_reconciliations(headers, serviceOrderCode, pageIndex):
        """按服务单号查找已生成的首次对账单。"""
        return SupplierReconciliation_Api._get_first_settlement(headers, "page", serviceOrderCode, pageIndex)

    @staticmethod
    def get_business_dates(headers, serviceOrderId):
        """读取指定服务单的实际业务日期及版本。"""
        return requests.get(
            f"{get_tms_base_url()}/api/order/supplierexpense/serviceorder/{serviceOrderId}/dates",
            headers=headers, timeout=15, allow_redirects=False,
        )

    @staticmethod
    def save_business_dates(headers, date_payload):
        """保存指定服务单的实际业务日期。"""
        return requests.post(
            f"{get_tms_base_url()}/api/order/supplierexpense/businessdates",
            headers=headers, json=date_payload, timeout=20, allow_redirects=False,
        )
