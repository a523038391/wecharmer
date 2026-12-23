import requests

from TMS_API.conf.baseconfig import get_tms_base_url


class ServiceOrder_Api:
    @staticmethod
    def _put(headers, path, payload):
        return requests.put(
            f"{get_tms_base_url()}{path}", headers=headers, json=payload,
            timeout=30, allow_redirects=False,
        )

    @staticmethod
    def get_supplier_service_order(headers, serviceOrderId):
        """查询当前供应商名下的服务单。"""
        return requests.get(
            f"{get_tms_base_url()}/api/order/serviceorder/my/{serviceOrderId}",
            headers=headers,
            timeout=15,
            allow_redirects=False,
        )

    @staticmethod
    def accept_service_order(headers, serviceOrderId, accept_payload):
        """供应商接收一张待接单的服务单。"""
        return ServiceOrder_Api._put(headers, f"/api/order/serviceorder/{serviceOrderId}/accept", accept_payload)

    @staticmethod
    def confirm_space(headers, serviceOrderId, release_payload):
        return ServiceOrder_Api._put(headers, f"/api/order/serviceorder/{serviceOrderId}/confirm-space", release_payload)

    @staticmethod
    def get_bill_type_options(headers, serviceOrderId):
        return requests.get(
            f"{get_tms_base_url()}/api/order/serviceorder/{serviceOrderId}/supplement-bill-type-options",
            headers=headers, timeout=15, allow_redirects=False,
        )

    @staticmethod
    def submit_customer_supplement(headers, serviceOrderId, supplement_payload):
        return ServiceOrder_Api._put(
            headers, f"/api/order/serviceorder/customer/{serviceOrderId}/submit-supplement", supplement_payload,
        )

    @staticmethod
    def save_bill_draft(headers, serviceOrderId, attachment_payload):
        return ServiceOrder_Api._put(headers, f"/api/order/serviceorder/{serviceOrderId}/bill-draft", attachment_payload)

    @staticmethod
    def save_declaration_form(headers, serviceOrderId, attachment_payload):
        return ServiceOrder_Api._put(
            headers, f"/api/order/serviceorder/{serviceOrderId}/declaration-form", attachment_payload,
        )

    @staticmethod
    def save_isf_information(headers, serviceOrderId, attachment_payload):
        return ServiceOrder_Api._put(
            headers, f"/api/order/serviceorder/{serviceOrderId}/isf-information", attachment_payload,
        )

    @staticmethod
    def confirm_bill(headers, serviceOrderId, bill_payload):
        return ServiceOrder_Api._put(headers, f"/api/order/serviceorder/{serviceOrderId}/confirm-bill", bill_payload)

    @staticmethod
    def update_customs_progress(headers, serviceOrderId, progress_payload):
        return ServiceOrder_Api._put(
            headers, f"/api/order/serviceorder/{serviceOrderId}/customs-progress", progress_payload,
        )
