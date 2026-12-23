# -*- coding: utf-8 -*-
import requests

from conf.baseconfig import waveecharmer_Host


class ContainerBillv2_Api:
    def refresh_clearance_batch(self, cookies, containerBillId, type):
        """刷新清关税率：1 暂估，2 结算。"""
        url = f"{waveecharmer_Host}/api/containerbill/{containerBillId}/refresh-clearance-batch"
        resp = requests.post(url=url, headers=cookies, params={"type": type}, timeout=30)
        print("刷新清关税率resp-----------\n" + resp.text)
        return resp
