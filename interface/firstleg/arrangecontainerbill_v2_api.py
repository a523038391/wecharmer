# -*- coding: utf-8 -*-
import json

import requests

from conf.baseconfig import waveecharmer_Host


class ArrangeContainerBillv2_Api:
    def page_deliverybill(self, cookies, payload):
        """按装柜通知等条件分页查询出货单。"""
        url = f"{waveecharmer_Host}/api/deliverybill/page"
        resp = requests.post(url=url, headers=cookies, json=payload, timeout=30)
        print("查询已排柜出货单resp-----------\n" + resp.text)
        return resp

    def confirmshipment_alreadycontainer(self, cookies, loadingadviceid):
        """按装柜通知 ID 一次确认已排柜发货。"""
        url = f"{waveecharmer_Host}/api/loadingadvice/confirmshipment/alreadycontainer/{loadingadviceid}"
        resp = requests.post(url=url, headers=cookies, timeout=30)
        print("已排柜确认发货resp-----------\n" + resp.text)
        return resp

    def page_arrangecontainerbill(self, cookies, payload, timeout=30):
        """查询已排柜状态，超时由轮询剩余时间限定。"""
        url = f"{waveecharmer_Host}/api/arrangecontainerv2/alreadycontainer/page"
        resp = requests.post(url=url, headers=cookies, json=payload, timeout=timeout)
        print("查询已排柜状态resp-----------\n" + resp.text)
        return resp

    def page_waitcontainerbill(self, cookies, payload):
        """查询待排柜明细，供创建已排柜使用。"""
        url = f"{waveecharmer_Host}/api/waitcontainerbillv2/page"
        resp = requests.post(url=url, headers=cookies, json=payload, timeout=30)
        print("查询待排柜明细resp-----------\n" + resp.text)
        return resp

    def create_arrangecontainerbill(self, cookies, payload):
        """创建已排柜 v2。"""
        url = f"{waveecharmer_Host}/api/arrangecontainerv2/alreadycontainer/create"
        print("创建已排柜v2入参-----------\n" + json.dumps(payload, ensure_ascii=False, indent=2))
        resp = requests.post(url=url, headers=cookies, json=payload, timeout=30)
        print("创建已排柜v2resp-----------\n" + resp.text)
        return resp

    def submit_arrangecontainerbill(self, cookies, payload):
        """提交已排柜 v2。"""
        url = f"{waveecharmer_Host}/api/arrangecontainerv2/alreadycontainer/submit"
        resp = requests.put(url=url, headers=cookies, json=payload, timeout=30)
        print("提交已排柜v2resp-----------\n" + resp.text)
        return resp

    def push_thirdwarehouse_arrangecontainerbill(self, cookies, payload):
        """推送三方仓创建入库单。"""
        url = f"{waveecharmer_Host}/api/arrangecontainerv2/alreadycontainer/thirdwarehouse/push"
        resp = requests.put(url=url, headers=cookies, json=payload, timeout=30)
        print("推送三方仓入库单resp-----------\n" + resp.text)
        return resp

    def createproduct_arrangecontainerbill(self, cookies, payload):
        """用户指定的页面操作接口：推送 SKU 信息、创建仓库 SKU 映射。"""
        url = f"{waveecharmer_Host}/api/arrangecontainerv2/alreadycontainer/thirdwarehouse/createproduct"
        resp = requests.put(url=url, headers=cookies, json=payload, timeout=30)
        print("创建货件（createproduct）resp-----------\n" + resp.text)
        return resp

    def confirmallocate_arrangecontainerbill(self, cookies, payload):
        """确认分配货件，海外仓传货件号 stockInBillCode。"""
        url = f"{waveecharmer_Host}/api/arrangecontainerv2/alreadycontainer/confirmallocate"
        resp = requests.put(url=url, headers=cookies, json=payload, timeout=None)
        print("确认分配货件resp-----------\n" + resp.text)
        return resp

    def get_pushthirdwarehouse(self, cookies, alreadyContainerBillId):
        """查询已排柜三方仓推送实际结果。"""
        url = f"{waveecharmer_Host}/api/arrangecontainerv2/alreadycontainer/pushthirdwarehouse"
        resp = requests.get(url=url, headers=cookies, params={"billIds": alreadyContainerBillId}, timeout=30)
        print("查询货件创建结果resp-----------\n" + resp.text)
        return resp

    def markattachmentcomplete_arrangecontainerbill(self, cookies, payload):
        """标记已排柜单附件完成。"""
        url = f"{waveecharmer_Host}/api/arrangecontainerv2/alreadycontainer/attachment/markattachmentcomplete"
        resp = requests.put(url=url, headers=cookies, json=payload, timeout=30)
        print("标记附件完成resp-----------\n" + resp.text)
        return resp

    def auto_generate_inspection(self, cookies):
        """触发自动生成验货申请任务，接口无请求参数。"""
        url = f"{waveecharmer_Host}/api/inspection/auto/generate/byalreadycontainer"
        resp = requests.post(url=url, headers=cookies, timeout=30)
        print("自动生成验货申请resp-----------\n" + resp.text)
        return resp

    def auto_generate_inspection_report(self, cookies):
        """触发自动生成验货报告任务，接口无请求参数。"""
        url = f"{waveecharmer_Host}/api/inspection/auto/generate/byrequire"
        resp = requests.post(url=url, headers=cookies, timeout=30)
        print("自动生成验货报告resp-----------\n" + resp.text)
        return resp

    def bookingcontainer_job(self, cookies):
        """触发已排柜订舱任务，接口无请求参数。"""
        url = f"{waveecharmer_Host}/api/arrangecontainerv2/alreadycontainer/bookingcontainer/job"
        resp = requests.post(url=url, headers=cookies, timeout=30)
        print("触发已排柜订舱任务resp-----------\n" + resp.text)
        return resp

    def supplierloadingvolumecheck(self, cookies, payload):
        """校验供应商装柜体积。"""
        url = f"{waveecharmer_Host}/api/towingquoterequest/adjustcontainerloadingsequence/supplierloadingvolumecheck"
        resp = requests.post(url=url, headers=cookies, json=payload, timeout=30)
        print("校验供应商装柜体积resp-----------\n" + resp.text)
        return resp

    def page_towingquoterequest(self, cookies, payload):
        """查询当前已排柜的拖车路线。"""
        url = f"{waveecharmer_Host}/api/towingquoterequest/page"
        resp = requests.get(url=url, headers=cookies, params=payload, timeout=30)
        print("查询拖车路线resp-----------\n" + resp.text)
        return resp

    def adjustcontainerloadingsequence(self, cookies, payload):
        """调整装柜顺序。"""
        url = f"{waveecharmer_Host}/api/towingquoterequest/adjustcontainerloadingsequence"
        resp = requests.post(url=url, headers=cookies, json=payload, timeout=30)
        print("调整装柜顺序resp-----------\n" + resp.text)
        return resp
