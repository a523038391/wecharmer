import os
from pathlib import Path


TMS_TEST_URL = "http://tms-test-api.wecharmer.cn:30902"
TMS_ROLES = ("platform", "customer", "supplier")
LOCAL_CONFIG_PATH = Path(__file__).with_name(".env.local")


def get_tms_base_url():
    """读取 TMS API 网关地址，默认使用测试环境。"""
    return (os.getenv("TMS_BASE_URL", "").strip() or TMS_TEST_URL).rstrip("/")


def load_local_config():
    """读取 TMS_API/conf 下的本地登录配置。"""
    try:
        lines = LOCAL_CONFIG_PATH.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return {}

    values = {}
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        key, separator, value = text.partition("=")
        if separator:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            values[key.strip()] = value
    return values


def get_tms_login_config(role, *, customer_profile=1, supplier_profile=1):
    """读取指定端的登录配置，进程环境变量优先于本地文件。"""
    role = role.strip().lower()
    if role not in TMS_ROLES:
        raise ValueError("TMS 登录角色必须为 platform、customer 或 supplier")

    local_config = load_local_config()
    prefix = f"TMS_{role.upper()}_"
    if role == "customer":
        if isinstance(customer_profile, bool) or not isinstance(customer_profile, int) or customer_profile < 1:
            raise ValueError("TMS 客户端账号序号必须为正整数")
        existing_prefix = f"TMS_CLIENT_{customer_profile}_"
        if customer_profile != 1:
            prefix = existing_prefix
    elif role == "supplier":
        if isinstance(supplier_profile, bool) or not isinstance(supplier_profile, int) or supplier_profile < 1:
            raise ValueError("TMS 供应商账号序号必须为正整数")
        if supplier_profile != 1:
            prefix = f"TMS_SUPPLIER_{supplier_profile}_"
        existing_prefix = prefix
    else:
        existing_prefix = prefix

    def configured_value(*keys):
        for source in (os.environ, local_config):
            for key in keys:
                if key in source:
                    return source[key]
        return None

    return (
        configured_value(f"{prefix}ACCOUNT", f"{existing_prefix}USERNAME"),
        configured_value(f"{prefix}PASSWORD", f"{existing_prefix}PASSWORD"),
        configured_value(f"{prefix}TENANT_NAME", f"{existing_prefix}TENANT_NAME"),
    )
