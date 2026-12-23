import requests

from TMS_API.conf.baseconfig import get_tms_login_config
from TMS_API.interface.account.account_api import Account_Api


class TmsLoginError(RuntimeError):
    """TMS 登录请求或响应不符合预期。"""


class Login:
    @staticmethod
    def login(role="platform", *, account=None, password=None, tenant_name=None,
              captcha_verify_param=None, customer_profile=1, supplier_profile=1):
        """登录 TMS，返回可直接传给 requests 的 headers。

        显式传入的参数优先，其次读取环境变量和本地配置。客户端和供应商端可指定账号序号。
        若服务端要求验证码，传入正常完成验证后得到的一次性参数。
        """
        config_account, config_password, config_tenant = get_tms_login_config(
            role, customer_profile=customer_profile, supplier_profile=supplier_profile,
        )
        account = config_account if account is None else account
        password = config_password if password is None else password
        tenant_name = config_tenant if tenant_name is None else tenant_name
        if not account or not account.strip() or not password:
            if role.strip().lower() == "supplier":
                raise ValueError(f"缺少 TMS 供应商账号 {supplier_profile} 的用户名或密码")
            raise ValueError(f"缺少 TMS {role} 端登录账号或密码")

        login_payload = {"account": account.strip(), "password": password}
        if tenant_name and tenant_name.strip():
            login_payload["tenantName"] = tenant_name.strip()
        if captcha_verify_param:
            login_payload["captchaVerifyParam"] = captcha_verify_param

        try:
            response = Account_Api.login(login_payload)
        except requests.RequestException as exc:
            raise TmsLoginError(f"TMS 登录请求失败（{type(exc).__name__}）") from None

        if response.status_code != 200:
            raise TmsLoginError(f"TMS 登录返回 HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            raise TmsLoginError("TMS 登录响应不是有效的 JSON") from None

        if not isinstance(body, dict):
            raise TmsLoginError("TMS 登录响应不是 JSON 对象")
        if body.get("code") != "Success":
            raise TmsLoginError("TMS 登录未成功，请核对账号、租户及验证码要求")

        token = body.get("result")
        if not isinstance(token, str) or not token or any(char.isspace() for char in token):
            raise TmsLoginError("TMS 登录成功响应未返回有效令牌")
        return {"Authorization": f"Bearer {token}"}
