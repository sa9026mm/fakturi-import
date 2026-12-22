import streamlit as st
import pandas as pd
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from PIL import Image
import io
import json
import os
import re
import time
import base64
import urllib.request
from difflib import SequenceMatcher
from icash_api import ICashClient

st.set_page_config(page_title="Импорт на фактури", layout="wide")
st.title("Автоматичен импорт на фактури")

class InvoiceRow(BaseModel):
    invoice_row_no: int = Field(
        default=0,
        description="Sequential row number printed on the invoice (1, 2, 3...) if present"
    )
    doc_name: str = Field(description="Exact product name from the invoice")
    barcode: str = Field(default="", description="Barcode/EAN if printed on invoice, otherwise empty")
    raw_qty: float = Field(description="Exact quantity printed in the Quantity (К-во / Брой) column on the invoice")
    pieces_per_pack: int = Field(
        default=1,
        description="Pieces per pack ONLY if the invoice bills by pack/box AND the unit price printed on the invoice is for the ENTIRE pack/box (e.g. 1 pack of 12 bottles priced at 14.40). If the quantity is already in individual pieces or unit price is for 1 single piece, return 1."
    )
    unit_price_no_vat: float = Field(
        description="Printed net unit price WITHOUT VAT on the invoice line (before or after line discount). If line has 100% discount or net line total is 0.00 or price cells are blank, return 0.0. All prices in these invoices are WITHOUT VAT, so NEVER divide by 1.20 unless table headers explicitly state 'с ДДС'."
    )
    net_line_total: float = Field(
        default=0.0,
        description="Final net line total WITHOUT VAT printed in the Total/Amount (Стойност / Сума) column AFTER all line discounts (0.0 if bonus/free or blank)"
    )

class InvoiceData(BaseModel):
    supplier_eik: str = Field(
        default="",
        description="9-digit EIK / Bulstat of the supplier (ЕИК на доставчика), NOT the buyer СТЕО 17 (205840843)"
    )
    doc_number: str = Field(description="Invoice or delivery note number")
    supplier_name: str = Field(
        default="",
        description="Supplier / issuer company name from the invoice (Доставчик / Изпълнител), NEVER the buyer СТЕО 17"
    )
    currency: str = Field(default="EUR", description="Currency: 'EUR' or 'BGN'")
    invoice_net_subtotal: float = Field(
        default=0.0,
        description="Printed 'Данъчна основа' (net total without VAT) at the bottom of the invoice, if visible, otherwise 0.0"
    )
    invoice_global_discount: float = Field(
        default=0.0,
        description="Printed global invoice-level discount ('Сума на отстъпка') at the bottom summary, if any, otherwise 0.0"
    )
    rows: list[InvoiceRow]
    doc_date: str = Field(default="", description="Invoice date in YYYY-MM-DD format (e.g. 2026-12-04)")

class CandidateChoice(BaseModel):
    row_index: int
    chosen_art_no: str = Field(description="Exact Art No from nomenclature or empty string if none matches")

class CandidateMatchList(BaseModel):
    matches: list[CandidateChoice]

def save_rules_to_github(new_rules_text):
    token = st.secrets.get("GITHUB_TOKEN", "") if hasattr(st, "secrets") else ""
    if not token:
        return False, "Липсва GITHUB_TOKEN в Secrets"
    repo = "sa9026mm/fakturi-import"
    path = "rules.txt"
    url = f"https://github.com{repo}/contents/{path}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "streamlit-fakturi-app"
    }
    try:
        sha = None
        try:
            req_get = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req_get, timeout=15) as resp:
                existing = json.loads(resp.read().decode("utf-8"))
                sha = existing.get("sha")
        except Exception:
            sha = None

        encoded_content = base64.b64encode(new_rules_text.encode("utf-8")).decode("ascii")
        payload = {
            "message": "Update rules.txt from Streamlit app",
            "content": encoded_content
        }
        if sha:
            payload["sha"] = sha

        req_put = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json"},
            method="PUT"
        )
        with urllib.request.urlopen(req_put, timeout=15) as resp_put:
            if resp_put.status in (200, 201):
                return True, "Запазено завинаги в GitHub!"
            return False, f"GitHub HTTP {resp_put.status}"
    except Exception as e:
        return False, f"Грешка при запис в GitHub: {e}"

def prepare_file(uploaded_file, max_size=1400):
    if uploaded_file.name.lower().endswith(".pdf"):
        return types.Part.from_bytes(data=uploaded_file.getvalue(), mime_type="application/pdf")
    image = Image.open(uploaded_file)
    if image.mode in ("RGBA", "P"):
        image = image.convert("RGB")
    if max(image.size) > max_size:
        image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=85)
    buf.seek(0)
    return Image.open(buf)

def clean_invoice_item_name(s):
    s = str(s).strip()
    s = re.sub(r'^#?ПОД\.?\s*', '', s, flags=re.IGNORECASE)
    s = re.sub(r'^\d{5,8}\s+', '', s)
    s = re.sub(r'/\s*(?:x|х)?\s*\d+\s*(?:бр\.?|кутии\s+в\s+стек|стек)?\s*/?', ' ', s, flags=re.IGNORECASE)
    s = re.sub(r'\b(?:ВП|ПЩ|БФ|МВ|BG)\b', ' ', s)
    s = re.sub(r'\bВА\s+Б\.ЕМИ\b', 'Еми', s, flags=re.IGNORECASE)
    s = re.sub(r'\bВА\s+Б\.ЛОКУМКИ\b', 'Суит + Локумки', s, flags=re.IGNORECASE)
    s = re.sub(r'\bВА\s+ГРИЗИНИ\b', 'Гризини', s, flags=re.IGNORECASE)
    s = re.sub(r'\bГО\s+В-ЛА\b', 'Вафла', s, flags=re.IGNORECASE)
    s = re.sub(r'\bВ-ЛА\b', 'Вафла', s, flags=re.IGNORECASE)
    s = re.sub(r'\bВ\.НАЯ\b', 'Вафли Ная', s, flags=re.IGNORECASE)
    s = re.sub(r'\bПР\s+', 'Престиж ', s, flags=re.IGNORECASE)
    s = re.sub(r'\bЕТА\b', 'Ети', s, flags=re.IGNORECASE)
    s = re.sub(r'\bБ-С\b', 'Бисквити', s, flags=re.IGNORECASE)
    s = re.sub(r'ТЕЧ\.ШОКОЛАД', 'Течен шоколад', s, flags=re.IGNORECASE)
    return " ".join(s.split())

def normalize_text(s):
    s = clean_invoice_item_name(s).lower()
    s = s.replace(",", ".")
    replacements = {
        "капи": "cappy", "джой": "joy", "зиро": "zero", "фанта": "fanta",
        "спрайт": "sprite", "кока кола": "coca cola", "кока-кола": "coca cola",
        "швепс": "schweppes", "банка": "банкя", "роса": "rosa",
        "хелл": "хел", "hell": "хел", "ксиксо": "хихо", "xixo": "хихо",
        "монстър": "monster", "фюзтий": "fuzetea", "фюз тий": "fuzetea",
        "чизи": "chizi", "юлкер": "ulker",
        "лото": "lotto", "лоакер": "loacker", "милка": "milka", "орео": "oreo",
        "бейк ролс": "bake rolls", "севън дейс": "7 days", "барни": "barni",
        "тук": "tuc", "сникърс": "snickers", "марс": "mars", "туикс": "twix",
        "баунти": "bounty", "кит кат": "kitkat", "нескафе": "nescafe", "якобс": "jacobs",
        "липтон": "lipton", "нести": "nestea", "ариана": "ariana", "загорка": "zagorka",
        "шуменско": "shumensko", "пиринско": "pirinsko", "старопрамен": "staropramen",
        "хайнекен": "heineken", "девин": "devin", "банкя": "bankya",
        "велинград": "velingrad", "горна баня": "gorna banya",
        "1.500": "1.5л", "2.00": "2л", "2.200": "2.2л", "1.20": "1.2л", "1.25": "1.25л",
        "1.0": "1л", "1.5": "1.5л", "2.0": "2л", "0.75": "750мл", "0.7": "700мл",
        "0.5": "500мл", "0.330": "330мл", "0.33": "330мл", "0.25": "250мл", "0.2": "200мл",
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    s = re.sub(r'\b(pet|x\d+|промо|promo|кен|can|бут|бутилка|стек|сан)\b', ' ', s)
    s = re.sub(r'(\d+(?:\.\d+)?)\s*(мл|ml|л|l|гр|г|g|кг|kg|бр)', r'\1\2', s)
    s = re.sub(r'[^а-яa-z0-9\s\.]', ' ', s)
    return " ".join(s.split())

def check_rules_and_barcode(doc_name, barcode, df_nomen, custom_rules):
    name_norm = normalize_text(doc_name)
    raw_lower = str(doc_name).lower().strip()
    clean_lower = clean_invoice_item_name(doc_name).lower().strip()
    barcode_clean = re.sub(r'\D', '', str(barcode or ''))

    for line in reversed(custom_rules.splitlines()):
        line_s = line.strip()
        if not line_s:
            continue

        m_empty = re.search(
            r'^-?\s*(.+?)\s*(?:->|→|=|:|влиза\s+под)\s*(?:остави\s+арт\s*№?\s*празен|\'\'|""|празен)\s*$',
            line_s,
            flags=re.IGNORECASE
        )
        if m_empty:
            kw_raw = m_empty.group(1).lower().strip()
            kw_norm = normalize_text(m_empty.group(1))
            if (kw_raw and (kw_raw in raw_lower or kw_raw in clean_lower)) or (kw_norm and len(kw_norm) >= 4 and kw_norm in name_norm):
                return "SKIP_RULE", "[Правило] Изключен (празен Арт No)"

        m = re.search(r'^-?\s*(.+?)\s*(?:->|→|=|:|влиза\s+под)\s*.*?(\d+)\s*$', line_s, flags=re.IGNORECASE)
        if m:
            kw_raw = m.group(1).lower().strip()
            kw_norm = normalize_text(m.group(1))
            if (kw_raw and (kw_raw in raw_lower or kw_raw in clean_lower)) or (kw_norm and len(kw_norm) >= 4 and kw_norm in name_norm):
                art = float(m.group(2))
                return art, f"[Правило] Арт No {int(art)}"

    if "шато карнобат" in name_norm and ("3л" in name_norm or "3 l" in name_norm):
        return 10.0, "[Правило] Шато Карнобат 3л (Арт No 10)"
    if "сайкъл" in name_norm and ("750" in name_norm or "0.75" in name_norm):
        return 18.0, "[Правило] Вино Сайкъл 750мл (Арт No 18)"
    if ("бианчи" in name_norm or "bianchi" in name_norm) and ("1кг" in name_norm or "1000г" in name_norm or "1 kg" in name_norm):
        return 1.0, "[Правило] Кафе Бианчи 1кг (Арт No 1)"
