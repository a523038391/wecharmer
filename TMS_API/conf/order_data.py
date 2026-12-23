from datetime import datetime, timedelta, timezone
from uuid import uuid4


TEST_BOND_NAME = "QA BOND ADDR 1773 1222"


def random_test_remark(action):
    """为单次测试操作生成便于识别的备注。"""
    return f"TMS自动化-{action}-{uuid4().hex[:10].upper()}"


def create_order_example():
    """组装 HIGO 测试环境的三服务客户端订单，附件由运行入口上传。"""
    today = datetime.now(timezone(timedelta(hours=8))).date()
    reference_no = f"PO-{today:%Y%m%d}-{uuid4().hex[:12].upper()}"

    return {
        # 客户端由登录账号绑定客户。平台端代客下单时填写实际 clientId。
        "referenceNo": reference_no,
        "contactName": "自动化测试联系人",
        "contactPhone": "13800000000",
        "contactEmail": "tms-order@example.com",
        "services": [
            {
                "serviceId": 1,  # 订舱海运。
                "referenceNo": f"{reference_no}-FF",
                # 需要分账时填写 split.allocations，并使用实际子客户标识。
            },
            {"serviceId": 3, "referenceNo": f"{reference_no}-EC"},  # 出口报关。
            {"serviceId": 4, "referenceNo": f"{reference_no}-IC"},  # 进口清关。
        ],
        # 从服务组合选取时可填写实际 matchedCombinationId。
        "remark": random_test_remark("创建订单"),
        "ffInfo": {
            "polId": 77,
            "podId": 79,
            "placeOfDeliveryType": "port",
            "placeOfDeliveryId": 78,
            "containerTypeId": 6,  # 40GP。
            "containerQty": 1,
            "cargoReadyDate": today.isoformat(),
            "expectedSailingDate": today.isoformat(),
            "expectedDeliveryDate": (today + timedelta(days=1)).isoformat(),
            "carrierId": 19,  # 测试船公司马士基。
            "vesselName": "TEST VESSEL",
            "voyageNo": "T001E",
            "freightPaymentTerm": "prepaid",
            "shipper": "Test Shipper Co., Ltd.",
            "consignee": "Test Consignee LLC",
            "notifyParty": "Test Notify Party LLC",
            "cargoItems": [{"nameCn": "户外椅", "nameEn": "Outdoor chair", "hsCode": "940179"}],
            "packageCount": 120,
            "packageType": "CTN",
            "packageDescription": "120 CARTONS",
            "grossWeight": 1600.0,
            "netWeight": 1450.0,
            "volume": 28.5,
            "shippingMarks": "TMS TEST / 1-120",
            "destinationAddress": "100 Test Avenue, Long Beach, CA, US",
        },
        "files": [],
        "customsEntrust": {
            "businessOrderNo": f"EC-{reference_no}",  # 兼容字段，以 businessOrderNos 为准。
            "businessOrderNos": [f"EC-{reference_no}"],
            "consolidated": False,
            "customsPort": "李朋测试起运港",
            "declarationType": "口岸报关",
            "originPort": "李朋测试起运港",
            "transportMode": "水路运输",
            "files": [],
            # 独立报关可填写 billNo。fileDetails 为系统回传的只读字段。
        },
        "borrowBond": True,
        "clearanceEntrust": {
            "clearancePortId": 79,  # 目录 ID 必须属于所选国家或地区。
            "containerNo": "MSCU1234566",
            "destinationCountryId": 2,
            # 选择地区时补充 destinationRegionId。
            "serviceOption": "clearance_isf",
            "files": [],
            # 仅清关场景可按契约手填 billNo。clearancePort 和 destinationName 由系统回填。
        },
        "clearanceItems": [
            {"name": "户外椅", "originCountryCode": "CN", "categoryCode": "Y1-E1"},
            # categoryName 和 originCountryName 由系统回填。
        ],
        # 不含订舱海运的报关或清关订单，填写主单 billNo。
    }
