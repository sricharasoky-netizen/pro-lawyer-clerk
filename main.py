import io
import json
import os
import re
import uuid
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dotenv import dotenv_values, load_dotenv
from flask import Flask, Response, abort, jsonify, request
from google import genai
from google.genai import types
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessagingApi,
    MessagingApiBlob,
    ReplyMessageRequest,
    ShowLoadingAnimationRequest,
    TextMessage,
)
from linebot.v3.webhooks import (
    FileMessageContent,
    ImageMessageContent,
    MessageEvent,
    TextMessageContent,
)
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from instructions import MASTER_LEGAL_INSTRUCTION

load_dotenv(override=True)
env_vars = dotenv_values(".env")


def get_secret(key_name: str) -> str:
    val = env_vars.get(key_name) or os.getenv(key_name) or ""
    return val.strip().strip('"').strip("'")


GOOGLE_API_KEY = get_secret("GOOGLE_API_KEY") or get_secret("GEMINI_API_KEY")
LINE_CHANNEL_SECRET = get_secret("LINE_CHANNEL_SECRET")
LINE_CHANNEL_ACCESS_TOKEN = get_secret("LINE_CHANNEL_ACCESS_TOKEN")

ai_client = genai.Client(
    api_key=GOOGLE_API_KEY,
    http_options=types.HttpOptions(timeout=18000),
)

PRIMARY_MODEL = "gemini-2.5-flash"

BASE_CONFIG = types.GenerateContentConfig(
    system_instruction=MASTER_LEGAL_INSTRUCTION,
    temperature=0.2,
)

SEARCH_CONFIG = types.GenerateContentConfig(
    system_instruction=MASTER_LEGAL_INSTRUCTION,
    temperature=0.2,
    tools=[types.Tool(google_search=types.GoogleSearch())],
)

SEARCH_KEYWORDS = (
    "ฎีกา",
    "ค้น",
    "สืบค้น",
    "หาข้อมูล",
    "ล่าสุด",
    "เว็บ",
    "อ้างอิง",
    "พ.ร.บ.",
    "พระราชบัญญัติ",
)
WAKE_WORDS = ("น้อนหนู", "@น้อนหนู", "เสมียน", "@เสมียน")
SUPPORTED_EXTENSIONS = (".pdf", ".doc", ".docx", ".txt")
MAX_FILE_BYTES = 10 * 1024 * 1024

THAI_DIGITS = str.maketrans("0123456789", "๐๑๒๓๔๕๖๗๘๙")

user_histories: dict[str, list[types.Content]] = {}
pending_media: dict[str, dict] = {}
cached_models: list[str] = []
GENERATED_PDF_STORE: dict[str, dict] = {}

app = Flask(__name__)
line_config = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(LINE_CHANNEL_SECRET)


# ==========================================
# COURT PDF GENERATOR (คำฟ้อง / คำร้อง / ใบแต่งทนาย)
# ==========================================

def to_thai_num(text) -> str:
    """แปลงเลขอารบิกเป็นเลขไทยทั้งหมดตามมาตรฐานศาลยุติธรรม"""
    if text is None:
        return ""
    return str(text).translate(THAI_DIGITS)


def sget(data: dict, key: str, default: str = "") -> str:
    """ดึงค่าจาก dict อย่างปลอดภัย แม้ AI ส่งค่า null (None) กลับมา"""
    if not isinstance(data, dict):
        return default
    val = data.get(key)
    if val is None or str(val).strip().lower() in ("", "none", "null"):
        return default
    return str(val).strip()


def _register_thai_font() -> str:
    """ลงทะเบียนฟอนต์ TH Sarabun สำหรับเขียนลงบนแบบพิมพ์ศาล PDF"""
    font_candidates = [
        "THSarabun/THSarabun.ttf",
        "THSarabunNew.ttf",
        "THSarabunPSK.ttf",
        "Sarabun-Regular.ttf",
        r"C:\Windows\Fonts\THSarabunPSK.ttf",
        r"C:\Windows\Fonts\THSarabunNew.ttf",
        r"C:\Windows\Fonts\tahoma.ttf",
    ]
    for fp in font_candidates:
        if os.path.exists(fp):
            try:
                pdfmetrics.registerFont(TTFont("ThaiCourtFont", fp))
                return "ThaiCourtFont"
            except Exception:
                continue
    return "Helvetica"


def _clean_moradok_from_kamrong_bytes(raw_pdf: bytes) -> bytes:
    """ลบคำว่า 'ขอจัดการมรดก' ออกจากไฟล์ คำร้อง__Sarabun.pdf อัตโนมัติ"""
    try:
        m = re.search(
            b"(7\\s+0\\s+obj[\\r\\n]+<<[^>]+>>[\\r\\n]+stream\\r?\\n)(.*?)(\\r?\\nendstream)",
            raw_pdf,
            re.DOTALL,
        )
        if not m:
            return raw_pdf
        dec = zlib.decompress(m.group(2))
        pattern = re.compile(
            b"BT[\\r\\n]+(?:(?!ET).)*?103\\.44 133\\.37 Tm(?:(?!ET).)*?ET[\\r\\n]+",
            re.DOTALL,
        )
        new_dec, count = pattern.subn(b"", dec)
        if count == 0:
            return raw_pdf
        new_comp = zlib.compress(new_dec)
        old_part = m.group(0)
        new_hdr = re.sub(
            b"/Length\\s+\\d+", f"/Length {len(new_comp)}".encode(), m.group(1)
        )
        return raw_pdf.replace(old_part, new_hdr + new_comp + m.group(3), 1)
    except Exception:
        return raw_pdf


def build_court_pdf_bytes(form_type: str, data: dict) -> tuple[bytes, str]:
    """สร้างไฟล์ PDF แบบพิมพ์ศาลตามประเภท: kamfong, kamrong, baitang (ปรับพิกัด Baseline ตรงเส้นประเป๊ะ)"""
    if not isinstance(data, dict):
        data = {}

    font_name = _register_thai_font()

    if form_type == "kamfong":
        tpl_candidates = ["คำฟ้อง__Sarabun.pdf", "ต้นแบบ_คำฟ้อง_Sarabun.pdf"]
        out_filename = "คำฟ้อง_กรอกข้อมูลแล้ว.pdf"
    elif form_type == "baitang":
        tpl_candidates = ["ใบแต่งทนาย_Sarabun.pdf", "ต้นแบบ_ใบแต่งทนาย_Sarabun.pdf"]
        out_filename = "ใบแต่งทนายความ_กรอกข้อมูลแล้ว.pdf"
    else:
        tpl_candidates = [
            "คำร้อง_ต้นแบบสะอาด_Sarabun.pdf",
            "คำร้อง__Sarabun.pdf",
            "ต้นแบบ_คำร้อง_Sarabun.pdf",
        ]
        out_filename = "คำร้อง_กรอกข้อมูลแล้ว.pdf"

    tpl_path = next((p for p in tpl_candidates if os.path.exists(p)), None)

    packet_p1 = io.BytesIO()
    c1 = canvas.Canvas(packet_p1, pagesize=A4)
    c1.setFont(font_name, 14)
    c1.setFillColorRGB(0.0, 0.08, 0.45)

    if form_type == "kamfong":
        c1.drawString(450, 734.5, to_thai_num(sget(data, "black_case_no")))
        c1.drawString(524, 734.5, to_thai_num(sget(data, "black_case_year")))
        c1.drawString(325, 685.5, to_thai_num(sget(data, "court_name")))
        c1.drawString(306, 660.5, to_thai_num(sget(data, "day")))
        c1.drawString(375, 660.5, to_thai_num(sget(data, "month")))
        c1.drawString(515, 660.5, to_thai_num(sget(data, "year_2digits")))
        c1.drawString(315, 635.5, to_thai_num(sget(data, "case_type", "แพ่ง")))
        c1.drawString(145, 610.5, to_thai_num(sget(data, "plaintiff")))
        c1.drawString(145, 558.5, to_thai_num(sget(data, "defendant")))
        c1.drawString(182, 514.5, to_thai_num(sget(data, "charge_or_claim")))
        c1.drawString(155, 489.5, to_thai_num(sget(data, "claim_amount_baht")))
        c1.drawString(355, 489.5, to_thai_num(sget(data, "claim_amount_satang", "-")))
        c1.drawString(
            178, 464.5, to_thai_num(sget(data, "plaintiff_full", sget(data, "plaintiff")))
        )
        c1.drawString(472, 439.5, to_thai_num(sget(data, "plaintiff_race", "ไทย")))
        c1.drawString(112, 415.5, to_thai_num(sget(data, "plaintiff_nationality", "ไทย")))
        c1.drawString(195, 415.5, to_thai_num(sget(data, "plaintiff_occupation")))
        c1.drawString(292, 415.5, to_thai_num(sget(data, "plaintiff_age", "-")))
        c1.drawString(418, 415.5, to_thai_num(sget(data, "plaintiff_addr_no")))
        c1.drawString(105, 388.5, to_thai_num(sget(data, "plaintiff_moo")))
        c1.drawString(200, 388.5, to_thai_num(sget(data, "plaintiff_road")))
        c1.drawString(385, 388.5, to_thai_num(sget(data, "plaintiff_soi")))
        c1.drawString(135, 363.5, to_thai_num(sget(data, "plaintiff_subdistrict")))
        c1.drawString(365, 363.5, to_thai_num(sget(data, "plaintiff_district")))
        c1.drawString(115, 338.5, to_thai_num(sget(data, "plaintiff_province")))
        c1.drawString(335, 338.5, to_thai_num(sget(data, "plaintiff_zipcode")))
        c1.drawString(
            128, 288.5, to_thai_num(sget(data, "defendant_full", sget(data, "defendant")))
        )
        c1.drawString(472, 263.5, to_thai_num(sget(data, "defendant_race", "ไทย")))
        c1.drawString(112, 239.5, to_thai_num(sget(data, "defendant_nationality", "ไทย")))
        c1.drawString(195, 239.5, to_thai_num(sget(data, "defendant_occupation")))
        c1.drawString(292, 239.5, to_thai_num(sget(data, "defendant_age", "-")))
        c1.drawString(418, 239.5, to_thai_num(sget(data, "defendant_addr_no")))
        c1.drawString(105, 212.5, to_thai_num(sget(data, "defendant_moo")))
        c1.drawString(200, 212.5, to_thai_num(sget(data, "defendant_road")))
        c1.drawString(385, 212.5, to_thai_num(sget(data, "defendant_soi")))
        c1.drawString(135, 187.5, to_thai_num(sget(data, "defendant_subdistrict")))
        c1.drawString(365, 187.5, to_thai_num(sget(data, "defendant_district")))
        c1.drawString(115, 162.5, to_thai_num(sget(data, "defendant_province")))
        c1.drawString(335, 162.5, to_thai_num(sget(data, "defendant_zipcode")))

        body_lines = data.get("body_lines")
        if not isinstance(body_lines, list):
            body_lines = [str(body_lines)] if body_lines else []
        p1_y = [87.5, 65.0]
        p1_x = [155.0, 80.0]
        for idx in range(min(2, len(body_lines))):
            c1.drawString(p1_x[idx], p1_y[idx], to_thai_num(body_lines[idx]))

    elif form_type == "baitang":
        c1.drawString(448, 753.0, to_thai_num(sget(data, "black_case_no")))
        c1.drawString(526, 753.0, to_thai_num(sget(data, "black_case_year")))
        c1.drawString(454, 730.0, to_thai_num(sget(data, "red_case_no")))
        c1.drawString(526, 730.0, to_thai_num(sget(data, "red_case_year")))
        c1.drawString(355, 707.0, to_thai_num(sget(data, "court_name")))
        c1.drawString(358, 684.0, to_thai_num(sget(data, "day")))
        c1.drawString(415, 684.0, to_thai_num(sget(data, "month")))
        c1.drawString(525, 684.0, to_thai_num(sget(data, "year_2digits")))
        c1.drawString(325, 661.0, to_thai_num(sget(data, "case_type", "แพ่ง")))
        c1.drawString(150, 616.0, to_thai_num(sget(data, "plaintiff")))
        c1.drawString(150, 548.5, to_thai_num(sget(data, "defendant")))
        c1.drawString(
            125, 525.5, to_thai_num(sget(data, "appointing_party", sget(data, "defendant")))
        )
        c1.drawString(130, 501.5, to_thai_num(sget(data, "lawyer_name")))
        c1.drawString(192, 478.0, to_thai_num(sget(data, "lawyer_license")))
        c1.drawString(
            325,
            302.5,
            to_thai_num(
                sget(data, "appointing_signer", sget(data, "appointing_party", sget(data, "defendant")))
            ),
        )
        c1.drawString(325, 195.5, to_thai_num(sget(data, "lawyer_name")))

    else:
        c1.drawString(105, 709.0, to_thai_num(sget(data, "petition_title", "คำร้องทั่วไป")))
        c1.drawString(455, 714.0, to_thai_num(sget(data, "black_case_no")))
        c1.drawString(533, 714.0, to_thai_num(sget(data, "black_case_year")))
        c1.drawString(455, 679.5, to_thai_num(sget(data, "red_case_no")))
        c1.drawString(533, 679.5, to_thai_num(sget(data, "red_case_year")))
        c1.drawString(335, 645.0, to_thai_num(sget(data, "court_name")))
        c1.drawString(318, 620.0, to_thai_num(sget(data, "day")))
        c1.drawString(388, 620.0, to_thai_num(sget(data, "month")))
        c1.drawString(523, 620.0, to_thai_num(sget(data, "year_2digits")))
        c1.drawString(325, 595.0, to_thai_num(sget(data, "case_type", "แพ่ง")))
        c1.drawString(150, 570.0, to_thai_num(sget(data, "plaintiff")))
        c1.drawString(150, 518.0, to_thai_num(sget(data, "defendant")))
        c1.drawString(188, 467.0, to_thai_num(sget(data, "petitioner_name")))
        c1.drawString(122, 418.0, to_thai_num(sget(data, "race", "ไทย")))
        c1.drawString(190, 418.0, to_thai_num(sget(data, "nationality", "ไทย")))
        c1.drawString(256, 418.0, to_thai_num(sget(data, "occupation")))
        c1.drawString(108, 391.0, to_thai_num(sget(data, "age", "-")))
        c1.drawString(215, 391.0, to_thai_num(sget(data, "addr_no")))
        c1.drawString(315, 391.0, to_thai_num(sget(data, "moo")))
        c1.drawString(395, 391.0, to_thai_num(sget(data, "road")))
        c1.drawString(140, 366.0, to_thai_num(sget(data, "soi")))
        c1.drawString(302, 366.0, to_thai_num(sget(data, "subdistrict")))
        c1.drawString(442, 366.0, to_thai_num(sget(data, "district")))
        c1.drawString(120, 341.0, to_thai_num(sget(data, "province")))
        c1.drawString(322, 341.0, to_thai_num(sget(data, "zipcode")))

        body_lines = data.get("body_lines")
        if not isinstance(body_lines, list):
            body_lines = [str(body_lines)] if body_lines else []
        p1_y = [258.0, 227.0, 195.5, 164.0]
        p1_x = [182.0, 88.0, 88.0, 88.0]
        for idx in range(min(4, len(body_lines))):
            c1.drawString(p1_x[idx], p1_y[idx], to_thai_num(body_lines[idx]))

        signer = sget(data, "signer_name", sget(data, "petitioner_name"))
        if signer:
            c1.drawString(315, 39.0, to_thai_num(signer))

    c1.save()
    packet_p1.seek(0)

    if not tpl_path:
        return packet_p1.getvalue(), out_filename

    with open(tpl_path, "rb") as f:
        raw_tpl = f.read()

    if form_type == "kamrong":
        raw_tpl = _clean_moradok_from_kamrong_bytes(raw_tpl)

    reader = PdfReader(io.BytesIO(raw_tpl))
    writer = PdfWriter()
    for p in reader.pages:
        writer.add_page(p)

    overlay1 = PdfReader(packet_p1).pages[0]
    writer.pages[0].merge_page(overlay1)

    out_buf = io.BytesIO()
    writer.write(out_buf)
    return out_buf.getvalue(), out_filename


def save_generated_pdf(pdf_bytes: bytes, filename: str) -> str:
    doc_id = uuid.uuid4().hex[:12]
    if len(GENERATED_PDF_STORE) >= 30:
        oldest_key = next(iter(GENERATED_PDF_STORE))
        GENERATED_PDF_STORE.pop(oldest_key, None)

    GENERATED_PDF_STORE[doc_id] = {
        "bytes": pdf_bytes,
        "filename": filename,
    }
    return doc_id


def detect_pdf_form_request(user_text: str) -> str | None:
    """ตรวจสอบว่าทนายสั่งให้สร้างไฟล์แบบพิมพ์ศาล PDF ชนิดใด (แยกจากโหมดข้อความล้วน อ.4)"""
    t = user_text.strip()
    plain_text_overrides = (
        "ข้อความล้วน",
        "เนื้อหาล้วน",
        "ไม่เอาฟอร์ม",
        "ไม่ต้องใช้ฟอร์ม",
        "อ.4",
        "อ.๔",
        "กด 5",
        "กด ๕",
    )
    pdf_action_keywords = (
        "สร้างไฟล์",
        "กรอกฟอร์ม",
        "ลงฟอร์ม",
        "ออกฟอร์ม",
        "ทำฟอร์ม",
        "สร้างฟอร์ม",
        "ขอไฟล์ pdf",
    )
    if any(p in t for p in plain_text_overrides) and not any(
        k in t for k in pdf_action_keywords
    ):
        return None

    if any(k in t for k in pdf_action_keywords):
        if "ใบแต่งทนาย" in t:
            return "baitang"
        if "คำฟ้อง" in t:
            return "kamfong"
        if any(w in t for w in ("คำร้อง", "คำแถลง", "คำขอ")):
            return "kamrong"
    return None


def generate_court_pdf_reply(
    session_id: str, user_text: str, form_type: str, host_url: str
) -> str:
    """ให้ Gemini สกัดข้อมูลอย่างรวดเร็วแล้วหยอดลงแบบพิมพ์ศาล PDF พร้อมส่งลิงก์ดาวน์โหลด"""
    try:
        history = user_histories.get(session_id, [])[-4:]

        if form_type == "baitang":
            fields_desc = (
                '{"black_case_no":"เช่น พ.๑๒๐๕","black_case_year":"เช่น ๖๗","red_case_no":"","red_case_year":"",'
                '"court_name":"ตัดคำว่าศาลออก เช่น จังหวัดสมุทรปราการ","day":"๒๘","month":"พฤศจิกายน","year_2digits":"๖๙",'
                '"case_type":"แพ่ง","plaintiff":"ชื่อโจทก์","defendant":"ชื่อจำเลย",'
                '"appointing_party":"ชื่อผู้แต่งทนาย","lawyer_name":"ชื่อทนายความ","lawyer_license":"เลขใบอนุญาต"}'
            )
        elif form_type == "kamfong":
            fields_desc = (
                '{"black_case_no":"","black_case_year":"","court_name":"ตัดคำว่าศาลออก","day":"","month":"","year_2digits":"",'
                '"case_type":"แพ่ง","plaintiff":"ชื่อโจทก์","defendant":"ชื่อจำเลย","charge_or_claim":"ข้อหา",'
                '"claim_amount_baht":"ทุนทรัพย์","plaintiff_addr_no":"","plaintiff_subdistrict":"","plaintiff_district":"",'
                '"plaintiff_province":"","defendant_addr_no":"","defendant_subdistrict":"","defendant_district":"",'
                '"defendant_province":"","body_lines":["บรรทัดที่ ๑","บรรทัดที่ ๒"]}'
            )
        else:
            fields_desc = (
                '{"petition_title":"เช่น คำร้องขอเลื่อนคดี","black_case_no":"","black_case_year":"","red_case_no":"","red_case_year":"",'
                '"court_name":"ตัดคำว่าศาลออก","day":"","month":"","year_2digits":"","case_type":"แพ่ง",'
                '"plaintiff":"ชื่อโจทก์","defendant":"ชื่อจำเลย","petitioner_name":"ชื่อผู้ร้อง","occupation":"ทนายความ",'
                '"body_lines":["บรรทัดที่ ๑","บรรทัดที่ ๒","บรรทัดที่ ๓","บรรทัดที่ ๔"],"signer_name":"ชื่อผู้ลงนาม"}'
            )

        schema_prompt = (
            f"คำสั่ง: {user_text}\n"
            f"สกัดข้อมูลใส่ JSON ตามโครงสร้างนี้เท่านั้น (ถ้าไม่ทราบให้ใส่ค่าว่าง \"\"): \n{fields_desc}"
        )

        contents = history + [
            types.Content(role="user", parts=[types.Part.from_text(text=schema_prompt)])
        ]
        parsed_data = {}
        for model_name in get_candidate_models():
            try:
                resp = ai_client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                )
                raw_json = (
                    (resp.text or "{}").strip().strip("`").removeprefix("json").strip()
                )
                loaded = json.loads(raw_json)
                if isinstance(loaded, list) and loaded:
                    parsed_data = loaded[0] if isinstance(loaded[0], dict) else {}
                elif isinstance(loaded, dict):
                    parsed_data = loaded
                if parsed_data:
                    break
            except Exception as e:
                print(f"⚠️ PDF JSON extract warning ({model_name}): {e}")
                continue

        pdf_bytes, filename = build_court_pdf_bytes(form_type, parsed_data)
        doc_id = save_generated_pdf(pdf_bytes, filename)
        base_url = (os.getenv("RENDER_EXTERNAL_URL") or host_url or "").rstrip("/")
        if base_url.startswith("http://") and "onrender.com" in base_url:
            base_url = "https://" + base_url[len("http://") :]
        download_url = f"{base_url}/download_pdf/{doc_id}"

        form_label = {
            "kamfong": "แบบพิมพ์คำฟ้อง (แบบ ๔)",
            "kamrong": "แบบพิมพ์คำร้อง/คำแถลง/คำขอ (แบบ ๗)",
            "baitang": "แบบพิมพ์ใบแต่งทนายความ (E-Filing)",
        }.get(form_type, "แบบพิมพ์ศาล")

        return (
            f"🏛️ น้อนหนูจัดทำไฟล์ PDF {form_label} ให้คุณครูเรียบร้อยแล้วค่ะ!\n\n"
            f"• ศาล: ศาล{to_thai_num(sget(parsed_data, 'court_name', '-'))}\n"
            f"• คดีหมายเลขดำ: {to_thai_num(sget(parsed_data, 'black_case_no', '-'))}/๒๕{to_thai_num(sget(parsed_data, 'black_case_year', '-'))}\n"
            f"• โจทก์: {to_thai_num(sget(parsed_data, 'plaintiff', '-'))}\n"
            f"• จำเลย: {to_thai_num(sget(parsed_data, 'defendant', '-'))}\n\n"
            f"📥 กดลิงก์นี้เพื่อเปิดดูและสั่งปริ้นท์ไฟล์ PDF ได้ทันทีค่ะ:\n{download_url}"
        )
    except Exception as err:
        return f"⚠️ เกิดข้อผิดพลาดขณะสร้างไฟล์ PDF: {err}"


# ==========================================
# DOCUMENT PARSER & AI ROUTER
# ==========================================

def extract_text_from_word_or_txt(data: bytes, filename: str) -> str:
    """แกะข้อความจากไฟล์ .docx, .doc และ .txt โดยไม่ต้องพึ่งไลบรารีภายนอก"""
    name_low = filename.lower()

    if name_low.endswith(".txt"):
        for enc in ("utf-8", "cp874", "tis-620", "utf-16"):
            try:
                return data.decode(enc)
            except Exception:
                continue
        return data.decode("utf-8", errors="ignore")

    if data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if "word/document.xml" in z.namelist():
                    xml_content = z.read("word/document.xml")
                    tree = ET.fromstring(xml_content)
                    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
                    paragraphs = []
                    for p in tree.iter(f"{ns}p"):
                        texts = [t.text for t in p.iter(f"{ns}t") if t.text]
                        if texts:
                            paragraphs.append("".join(texts))
                    extracted = "\n".join(paragraphs).strip()
                    if extracted:
                        return extracted
        except Exception as e:
            print(f"⚠️ DOCX parse warning: {e}")

    chunks = []
    try:
        text_u16 = data.decode("utf-16le", errors="ignore")
        found_u16 = re.findall(
            r"[\u0e00-\u0e7fA-Za-z0-9\s\.,\-\(\)/:;'\"฿%\r\n]{6,}", text_u16
        )
        chunks.extend(
            c.strip() for c in found_u16 if re.search(r"[\u0e01-\u0e4f]{2,}", c)
        )
    except Exception:
        pass

    if not chunks:
        try:
            text_cp874 = data.decode("cp874", errors="ignore")
            found_cp874 = re.findall(
                r"[\u0e00-\u0e7fA-Za-z0-9\s\.,\-\(\)/:;'\"฿%\r\n]{8,}", text_cp874
            )
            chunks.extend(
                c.strip() for c in found_cp874 if re.search(r"[\u0e01-\u0e4f]{3,}", c)
            )
        except Exception:
            pass

    cleaned = "\n".join(chunks).strip()
    return cleaned[:35000]


def get_candidate_models() -> list[str]:
    global cached_models
    if cached_models:
        return cached_models

    models = ["gemini-2.5-flash", "gemini-2.0-flash"]
    try:
        for m in ai_client.models.list():
            name = (getattr(m, "name", "") or "").replace("models/", "")
            if (
                "gemini" in name
                and "flash" in name
                and not any(
                    skip in name
                    for skip in ("tts", "image", "audio", "embedding", "vision")
                )
                and name not in models
            ):
                models.append(name)
    except Exception as e:
        print(f"⚠️ Cannot list models: {e}")

    cached_models = models[:4]
    return cached_models


def get_chat_session_id(event: MessageEvent) -> str:
    source_type = getattr(event.source, "type", "user")
    if source_type == "group":
        return f"group_{getattr(event.source, 'group_id', 'default')}"
    if source_type == "room":
        return f"room_{getattr(event.source, 'room_id', 'default')}"
    return f"user_{getattr(event.source, 'user_id', 'default')}"


def generate_smart_reply(
    session_id: str,
    user_text: str,
    media_bytes: bytes | None = None,
    mime_type: str | None = None,
    extracted_doc_text: str | None = None,
    doc_filename: str | None = None,
) -> str | None:
    history = user_histories.get(session_id, [])

    user_parts = []
    if media_bytes and mime_type:
        user_parts.append(types.Part.from_bytes(data=media_bytes, mime_type=mime_type))

    full_prompt = user_text
    if extracted_doc_text:
        full_prompt = (
            f"📄 [เนื้อหาจากไฟล์เอกสาร '{doc_filename or 'เอกสาร Word'}']:\n"
            f"{extracted_doc_text}\n\n"
            f"📌 [คำสั่งของคุณครู]: {user_text}"
        )

    user_parts.append(types.Part.from_text(text=full_prompt))

    contents = history + [types.Content(role="user", parts=user_parts)]
    use_search = any(kw in user_text for kw in SEARCH_KEYWORDS) and not media_bytes
    candidate_models = get_candidate_models()
    last_error = ""

    for idx, model_name in enumerate(candidate_models):
        cfg = SEARCH_CONFIG if (idx == 0 and use_search) else BASE_CONFIG
        try:
            response = ai_client.models.generate_content(
                model=model_name,
                contents=contents,
                config=cfg,
            )
            reply = (response.text or "").strip()
            if reply:
                text_only_turn = types.Content(
                    role="user", parts=[types.Part.from_text(text=full_prompt[:4000])]
                )
                model_turn = types.Content(
                    role="model", parts=[types.Part.from_text(text=reply)]
                )
                user_histories[session_id] = (
                    history + [text_only_turn, model_turn]
                )[-8:]
                return reply
        except Exception as err:
            last_error = str(err)
            print(f"⚠️ Model {model_name} failed: {last_error}")
            if cfg is SEARCH_CONFIG:
                try:
                    response = ai_client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=BASE_CONFIG,
                    )
                    reply = (response.text or "").strip()
                    if reply:
                        text_only_turn = types.Content(
                            role="user",
                            parts=[types.Part.from_text(text=full_prompt[:4000])],
                        )
                        model_turn = types.Content(
                            role="model", parts=[types.Part.from_text(text=reply)]
                        )
                        user_histories[session_id] = (
                            history + [text_only_turn, model_turn]
                        )[-8:]
                        return reply
                except Exception as retry_err:
                    last_error = str(retry_err)

    return f"⏳ ขณะนี้เซิร์ฟเวอร์ AI ต้นทางคิวแน่นชั่วคราว รบกวนเรียกน้อนหนูใหม่อีกครั้งนะคะ ({last_error[:100]})"


def clean_line_text(text: str) -> str:
    """ล้างเครื่องหมาย Markdown ออกเพื่อให้ก๊อปปี้จาก LINE ไปวางในฟอร์ม อ.4 ได้ทันที"""
    if not text:
        return ""
    text = re.sub(r"```[a-zA-Z0-9_-]*\n?", "", text)
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.MULTILINE)
    return text.strip()


def split_text_for_line(text: str, max_length: int = 4500) -> list[str]:
    text = clean_line_text(text) or "ขออภัยค่ะ ระบบไม่สามารถสร้างคำตอบได้ในขณะนี้ค่ะ"
    if len(text) <= max_length:
        return [text]
    chunks = []
    while text and len(chunks) < 5:
        if len(text) <= max_length:
            chunks.append(text)
            break
        split_pos = text.rfind("\n", 0, max_length)
        if split_pos == -1 or split_pos < max_length // 2:
            split_pos = max_length
        chunks.append(text[:split_pos].strip())
        text = text[split_pos:].strip()
    return chunks


@app.route("/", methods=["GET"])
def health_check():
    return jsonify(
        {
            "status": "ok",
            "models": get_candidate_models(),
            "group_shield": True,
            "supported_files": SUPPORTED_EXTENSIONS,
            "pdf_court_forms": ["kamfong", "kamrong", "baitang"],
        }
    )


@app.route("/download_pdf/<doc_id>", methods=["GET"])
def download_generated_pdf(doc_id: str):
    item = GENERATED_PDF_STORE.get(doc_id)
    if not item:
        abort(404, description="ไม่พบไฟล์ PDF หรือไฟล์หมดอายุแล้วค่ะ")
    return Response(
        item["bytes"],
        mimetype="application/pdf",
        headers={
            "Content-Disposition": "inline; filename=court_form.pdf"
        },
    )


@app.route("/callback", methods=["POST"])
@app.route("/webhook", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400, description="Invalid LINE signature")
    return "OK", 200


@handler.add(MessageEvent, message=TextMessageContent)
def handle_text_message(event: MessageEvent):
    source_type = getattr(event.source, "type", "user")
    is_group = source_type in ("group", "room")
    session_id = get_chat_session_id(event)
    raw_text = event.message.text.strip()

    if is_group:
        matched_wake = next((w for w in WAKE_WORDS if raw_text.startswith(w)), None)
        if not matched_wake:
            return
        user_text = raw_text[len(matched_wake) :].strip(" :,-")
        if not user_text:
            if session_id in pending_media:
                user_text = "ช่วยอ่านและวิเคราะห์เอกสารหรือรูปภาพล่าสุดที่ส่งเข้ามาในห้องนี้ตามหลักกฎหมายให้หน่อยค่ะ"
            else:
                user_text = "สวัสดีจ้าน้อนหนู รายงานตัวสั้นๆ ให้พี่ๆ ทนายความในกลุ่มฟังหน่อย"
    else:
        matched_wake = next((w for w in WAKE_WORDS if raw_text.startswith(w)), None)
        user_text = (
            raw_text[len(matched_wake) :].strip(" :,-") if matched_wake else raw_text
        ) or raw_text

    with ApiClient(line_config) as api_client:
        line_bot_api = MessagingApi(api_client)

        if user_text.lower() in {"เริ่มใหม่", "ล้างความจำ", "reset", "clear"}:
            user_histories.pop(session_id, None)
            pending_media.pop(session_id, None)
            line_bot_api.reply_message(
                ReplyMessageRequest(
                    reply_token=event.reply_token,
                    messages=[
                        TextMessage(
                            text="🧹 ล้างความจำและไฟล์ค้างในห้องนี้เรียบร้อยแล้วค่ะ พร้อมรับคำสั่งใหม่ค่ะ!"
                        )
                    ],
                )
            )
            return

        if not is_group and getattr(event.source, "user_id", None):
            try:
                line_bot_api.show_loading_animation(
                    ShowLoadingAnimationRequest(
                        chatId=event.source.user_id, loadingSeconds=25
                    )
                )
            except Exception:
                pass

        # ตรวจสอบคำสั่งสร้างไฟล์แบบพิมพ์ศาล PDF (คำฟ้อง / คำร้อง / ใบแต่งทนาย)
        form_type = detect_pdf_form_request(user_text)
        if form_type:
            reply_pdf_msg = generate_court_pdf_reply(
                session_id,
                user_text,
                form_type=form_type,
                host_url=request.host_url,
            )
            line_bot_api.reply_message(
                ReplyMessageRequest(
                    reply_token=event.reply_token,
                    messages=[TextMessage(text=reply_pdf_msg)],
                )
            )
            return

        media_item = pending_media.pop(session_id, None)
        media_bytes = media_item.get("bytes") if media_item else None
        mime_type = media_item.get("mime_type") if media_item else None
        extracted_doc_text = media_item.get("text") if media_item else None
        doc_filename = media_item.get("filename") if media_item else None

        reply_text = generate_smart_reply(
            session_id,
            user_text,
            media_bytes=media_bytes,
            mime_type=mime_type,
            extracted_doc_text=extracted_doc_text,
            doc_filename=doc_filename,
        )
        if reply_text:
            messages = [TextMessage(text=c) for c in split_text_for_line(reply_text)]
            line_bot_api.reply_message(
                ReplyMessageRequest(reply_token=event.reply_token, messages=messages)
            )


@handler.add(MessageEvent, message=ImageMessageContent)
def handle_image_message(event: MessageEvent):
    source_type = getattr(event.source, "type", "user")
    is_group = source_type in ("group", "room")
    session_id = get_chat_session_id(event)

    with ApiClient(line_config) as api_client:
        blob_api = MessagingApiBlob(api_client)
        line_bot_api = MessagingApi(api_client)

        try:
            img_bytes = bytes(blob_api.get_message_content(event.message.id))
        except Exception as e:
            print(f"⚠️ Failed to download image: {e}")
            return

        if len(img_bytes) > MAX_FILE_BYTES:
            if not is_group:
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[
                            TextMessage(
                                text="⚠️ รูปภาพมีขนาดใหญ่เกิน ๑๐ MB รบกวนส่งผ่านน้อนหนูบนเว็บ AiPASS แทนนะคะ"
                            )
                        ],
                    )
                )
            return

        if is_group:
            pending_media[session_id] = {"bytes": img_bytes, "mime_type": "image/jpeg"}
            return

        if getattr(event.source, "user_id", None):
            try:
                line_bot_api.show_loading_animation(
                    ShowLoadingAnimationRequest(
                        chatId=event.source.user_id, loadingSeconds=25
                    )
                )
            except Exception:
                pass

        prompt = "ช่วยอ่านข้อความในภาพนี้ทั้งหมดอย่างละเอียด สรุปข้อเท็จจริง วันเวลา จำนวนเงิน คู่กรณี และจุดสังเกตทางกฎหมายให้ครบถ้วนค่ะ"
        reply_text = generate_smart_reply(
            session_id, prompt, media_bytes=img_bytes, mime_type="image/jpeg"
        )
        if reply_text:
            messages = [TextMessage(text=c) for c in split_text_for_line(reply_text)]
            line_bot_api.reply_message(
                ReplyMessageRequest(reply_token=event.reply_token, messages=messages)
            )


@handler.add(MessageEvent, message=FileMessageContent)
def handle_file_message(event: MessageEvent):
    source_type = getattr(event.source, "type", "user")
    is_group = source_type in ("group", "room")
    session_id = get_chat_session_id(event)
    file_name = getattr(event.message, "file_name", "document") or "document"
    name_low = file_name.lower()

    if not name_low.endswith(SUPPORTED_EXTENSIONS):
        if not is_group:
            with ApiClient(line_config) as api_client:
                MessagingApi(api_client).reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[
                            TextMessage(
                                text="📄 ขณะนี้น้อนหนูรองรับไฟล์ Word (.doc, .docx), PDF (.pdf), ข้อความ (.txt) และรูปภาพนะคะ"
                            )
                        ],
                    )
                )
        return

    with ApiClient(line_config) as api_client:
        blob_api = MessagingApiBlob(api_client)
        line_bot_api = MessagingApi(api_client)

        try:
            file_bytes = bytes(blob_api.get_message_content(event.message.id))
        except Exception as e:
            print(f"⚠️ Failed to download file: {e}")
            return

        if len(file_bytes) > MAX_FILE_BYTES:
            line_bot_api.reply_message(
                ReplyMessageRequest(
                    reply_token=event.reply_token,
                    messages=[
                        TextMessage(
                            text=f"📄 ไฟล์ {file_name} มีขนาดใหญ่เกิน ๑๐ MB แนะนำให้อัปโหลดให้น้อนหนูบนเว็บ AiPASS แทนนะคะ"
                        )
                    ],
                )
            )
            return

        if name_low.endswith(".pdf"):
            if is_group:
                pending_media[session_id] = {
                    "bytes": file_bytes,
                    "mime_type": "application/pdf",
                    "filename": file_name,
                }
                return

            if getattr(event.source, "user_id", None):
                try:
                    line_bot_api.show_loading_animation(
                        ShowLoadingAnimationRequest(
                            chatId=event.source.user_id, loadingSeconds=25
                        )
                    )
                except Exception:
                    pass

            prompt = f"ช่วยอ่านไฟล์เอกสาร PDF ชื่อ '{file_name}' นี้และสรุปข้อเท็จจริง ประเด็นข้อกฎหมาย และจุดสำคัญให้ครบถ้วนค่ะ"
            reply_text = generate_smart_reply(
                session_id,
                prompt,
                media_bytes=file_bytes,
                mime_type="application/pdf",
            )
        else:
            extracted_text = extract_text_from_word_or_txt(file_bytes, file_name)
            if not extracted_text:
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[
                            TextMessage(
                                text=f"⚠️ ไม่สามารถดึงข้อความจากไฟล์ {file_name} ได้ แนะนำให้บันทึกเป็นไฟล์ .docx หรือ .pdf แล้วส่งใหม่อีกครั้งนะคะ"
                            )
                        ],
                    )
                )
                return

            if is_group:
                pending_media[session_id] = {
                    "text": extracted_text,
                    "filename": file_name,
                }
                return

            if getattr(event.source, "user_id", None):
                try:
                    line_bot_api.show_loading_animation(
                        ShowLoadingAnimationRequest(
                            chatId=event.source.user_id, loadingSeconds=25
                        )
                    )
                except Exception:
                    pass

            prompt = "ช่วยอ่านและวิเคราะห์เอกสารฉบับนี้ สรุปข้อเท็จจริง ประเด็นข้อกฎหมาย และตรวจหาช่องโหว่ให้ครบถ้วนค่ะ"
            reply_text = generate_smart_reply(
                session_id,
                prompt,
                extracted_doc_text=extracted_text,
                doc_filename=file_name,
            )

        if reply_text:
            messages = [TextMessage(text=c) for c in split_text_for_line(reply_text)]
            line_bot_api.reply_message(
                ReplyMessageRequest(reply_token=event.reply_token, messages=messages)
            )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port, debug=False)
