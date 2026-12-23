import requests

from TMS_API.conf.baseconfig import get_tms_base_url


class Account_Api:
    @staticmethod
    def get_current_user(headers):
        """查询当前登录用户及其所属供应商。"""
        return requests.get(
            f"{get_tms_base_url()}/api/account/currentuserinfo",
            headers=headers, timeout=15, allow_redirects=False,
        )

    @staticmethod
    def login(login_payload):
        """提交 TMS 用户登录请求，返回原始响应。"""
        return requests.post(
            f"{get_tms_base_url()}/api/account/login",
            json=login_payload,
            timeout=15,
            allow_redirects=False,
        )
