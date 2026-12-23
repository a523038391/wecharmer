import requests

from TMS_API.conf.baseconfig import get_tms_base_url


class File_Api:
    @staticmethod
    def upload(headers, file_payload, *, private=False):
        """上传普通附件，或上传进口清关私有附件。"""
        path = "/api/order/order/clearance-attachment/upload" if private else "/api/file/uploadfile"
        return requests.post(
            f"{get_tms_base_url()}{path}",
            headers=headers,
            json=file_payload,
            timeout=20,
            allow_redirects=False,
        )
