import base64
import re
from urllib.parse import unquote, urlsplit

from TMS_API.interface.file.file_api import File_Api


def build_test_pdf(reference, label):
    """生成一页带参考号的测试 PDF。"""
    content = (
        f"BT /F1 12 Tf 40 180 Td (TMS TEST ONLY - {reference} - {label}) Tj ET"
    ).encode("ascii")
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 220] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"\nendstream",
    )
    document = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(document))
        document.extend(f"{index} 0 obj\n".encode("ascii") + obj + b"\nendobj\n")

    xref_offset = len(document)
    object_count = len(objects) + 1
    document.extend(f"xref\n0 {object_count}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets:
        document.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    document.extend(
        f"trailer\n<< /Size {object_count} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    return bytes(document)


def upload_test_pdf(headers, reference, label, *, private=False):
    """上传当前订单的测试附件，并组装创建订单需要的字段。"""
    attachment_reference = re.sub(r"[^A-Za-z0-9_-]", "_", reference)
    pdf_bytes = build_test_pdf(attachment_reference, label)
    file_name = f"{attachment_reference}-{label}.pdf"
    file_info = {"fileName": file_name, "fileSize": len(pdf_bytes), "fileType": "application/pdf"}
    binary_data = base64.b64encode(pdf_bytes).decode("ascii")
    if private:
        file_payload = {**file_info, "binaryData": binary_data}
    else:
        file_payload = {"fileName": file_name, "binaryData": binary_data, "expire": 7}

    upload_resp = File_Api.upload(headers, file_payload, private=private)
    if upload_resp.status_code != 200:
        raise RuntimeError(f"订单附件上传失败（{label}，HTTP {upload_resp.status_code}）")
    upload_body = upload_resp.json()
    if upload_body.get("code") != "Success":
        raise RuntimeError(f"订单附件上传失败（{label}）：{upload_body.get('errorMessage') or upload_body.get('code')}")

    upload_result = upload_body.get("result")
    file_url = upload_result.get("fileUrl") if private and isinstance(upload_result, dict) else upload_result
    if not isinstance(file_url, str) or not file_url:
        raise RuntimeError(f"订单附件上传响应缺少文件地址（{label}）")
    if not private:
        file_info["fileKey"] = unquote(urlsplit(file_url).path.lstrip("/"))
    return {**file_info, "fileUrl": file_url}


def upload_order_attachments(headers, order_payload):
    """按订单包含的委托资料补充测试附件，保留调用方已提供的附件。"""
    reference = order_payload["referenceNo"]
    if not order_payload.get("files"):
        order_payload["files"] = [upload_test_pdf(headers, reference, "order")]

    customs = order_payload.get("customsEntrust")
    if customs is not None and not customs.get("files"):
        customs["files"] = [upload_test_pdf(headers, reference, "export")]

    clearance = order_payload.get("clearanceEntrust")
    if clearance is not None and not clearance.get("files"):
        clearance["files"] = [upload_test_pdf(headers, reference, "clearance", private=True)]
