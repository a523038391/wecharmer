import requests

from TMS_API.conf.baseconfig import get_tms_base_url


class Order_Api:
    @staticmethod
    def get_service_page(headers, name, pageIndex):
        """查询指定中文名称的启用服务。"""
        return requests.get(
            f"{get_tms_base_url()}/api/service/page", headers=headers,
            params={"nameCn": name, "enabled": "true", "pageIndex": pageIndex, "pageSize": 50},
            timeout=15, allow_redirects=False,
        )

    @staticmethod
    def create_order(headers, order_payload):
        """创建 TMS 主订单，返回原始响应。"""
        return requests.post(
            f"{get_tms_base_url()}/api/order/order",
            headers=headers,
            json=order_payload,
            timeout=30,
            allow_redirects=False,
        )

    @staticmethod
    def get_order_page(headers, orderCode, pageIndex):
        """按 TMS 订单号查询主订单分页。"""
        return requests.get(
            f"{get_tms_base_url()}/api/order/order/page",
            headers=headers,
            params={"orderCode": orderCode, "pageIndex": pageIndex, "pageSize": 50},
            timeout=15,
            allow_redirects=False,
        )

    @staticmethod
    def get_order(headers, orderId):
        """查询主订单详情。"""
        return requests.get(
            f"{get_tms_base_url()}/api/order/order/{orderId}",
            headers=headers,
            timeout=15,
            allow_redirects=False,
        )

    @staticmethod
    def dispatch_order(headers, orderId, dispatch_payload):
        """按本次选中的委托服务提交拆解派单。"""
        return requests.post(
            f"{get_tms_base_url()}/api/order/order/{orderId}/dispatch",
            headers=headers,
            json=dispatch_payload,
            timeout=30,
            allow_redirects=False,
        )

    @staticmethod
    def get_clearance_material(headers, orderId):
        """读取客户委托及平台清关草稿。"""
        return requests.get(
            f"{get_tms_base_url()}/api/order/order/{orderId}/clearance-material",
            headers=headers,
            timeout=15,
            allow_redirects=False,
        )

    @staticmethod
    def get_bond_options(headers, name):
        """按名称查询已启用的 Bond 候选档案。"""
        return requests.get(
            f"{get_tms_base_url()}/api/order/bond/order-options",
            headers=headers, params={"keyword": name}, timeout=15, allow_redirects=False,
        )

    @staticmethod
    def get_shipping_companies(headers, name):
        """按名称查询放舱可选的启用船公司。"""
        return requests.get(
            f"{get_tms_base_url()}/api/shippingcompany/list",
            headers=headers, params={"shippingCompanyName": name, "able": 1}, timeout=15, allow_redirects=False,
        )

    @staticmethod
    def assign_order_bond(headers, orderId, bondId):
        """由平台确认订单首次借用的 Bond 档案。"""
        return requests.post(
            f"{get_tms_base_url()}/api/order/bond/assign-order",
            headers=headers,
            json={"orderId": orderId, "bondId": bondId},
            timeout=20,
            allow_redirects=False,
        )

    @staticmethod
    def save_clearance_material(headers, orderId, clearance_payload):
        """保存并确认平台清关委托资料。"""
        return requests.put(
            f"{get_tms_base_url()}/api/order/order/{orderId}/clearance-material",
            headers=headers,
            json=clearance_payload,
            timeout=30,
            allow_redirects=False,
        )
