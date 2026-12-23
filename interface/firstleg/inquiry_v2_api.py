# -*- coding: utf-8 -*-
import requests

from conf.baseconfig import waveecharmer_Host


class Inquiryv2_Api:
    def page_bookingcontainer(self, cookies, payload):
        """查询关联订柜单。"""
        url = f"{waveecharmer_Host}/api/bookingcontainer/page"
        resp = requests.post(url=url, headers=cookies, json=payload, timeout=30)
        print("获取订柜单列表resp-----------\n" + resp.text)
        return resp

    def create_inquiry(self, cookies, payload):
        """创建海运询价单。"""
        url = f"{waveecharmer_Host}/api/inquiry/create"
        resp = requests.post(url=url, headers=cookies, json=payload, timeout=30)
        print("创建询价单resp-----------\n" + resp.text)
        return resp

    def page_inquiry(self, cookies, payload):
        """查询海运询价单列表。"""
        url = f"{waveecharmer_Host}/api/inquiry/page"
        resp = requests.post(url=url, headers=cookies, json=payload, timeout=30)
        print("获取询价单列表resp-----------\n" + resp.text)
        return resp

    def inquiry_review(self, id, cookies):
        """询价单送审。"""
        url = f"{waveecharmer_Host}/api/inquiry/ask-approval"
        resp = requests.put(url=url, headers=cookies, params={"id": id}, timeout=30)
        print("询价单送审resp-----------\n" + resp.text)
        return resp
