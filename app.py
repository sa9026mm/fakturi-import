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

    # Четем отдолу нагоре, за да може най-новите добавени правила да имат приоритет
    for line in reversed(custom_rules.splitlines()):
        line_s = line.strip()
        if not line_s:
            continue

        # Проверка за правило за изключване (остави празен Арт №)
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
    if "мляко" in name_norm and ("1л" in name_norm or "1 l" in name_norm or "1000мл" in name_norm):
        return 4.0, "[Правило] Мляко 1л -> 20бр x 50мл (Арт No 4)"

    if len(barcode_clean) >= 6 and '_bc' in df_nomen.columns:
        bc_matches = df_nomen[df_nomen['_bc'] == barcode_clean]
        if not bc_matches.empty:
            row = bc_matches.iloc[0]
            return float(row['_art']), f"[Баркод] {row['Име на артикул']}"
    return None, None


def local_fallback_match(doc_name, df_clean):
    name_norm = normalize_text(doc_name)
    tokens = [t for t in name_norm.split() if len(t) >= 2]
    if not tokens:
        return None
    vol_tokens = [t for t in tokens if re.match(r'^\d+(?:\.\d+)?(?:мл|л|гр|кг)$', t)]
    brand_tokens = [t for t in tokens if t not in vol_tokens]
    if not brand_tokens:
        return None

    best_art = None
    best_score = 0.0
    for _, r in df_clean.iterrows():
        cand_norm = r['_norm']
        if vol_tokens:
            if not any(vt in cand_norm for vt in vol_tokens):
                continue
        matched_brands = sum(1 for bt in brand_tokens if bt in cand_norm)
        if matched_brands == 0:
            continue
        score = matched_brands / len(brand_tokens)
        if vol_tokens and any(vt in cand_norm for vt in vol_tokens):
            score += 0.35
        if score > best_score and score >= 0.75:
            best_score = score
            best_art = float(r['_art'])
    return best_art


def filter_catalog_candidates(rows_data, df_clean, max_per_row=25):
    candidate_ids = set()
    for r in rows_data:
        name_norm = normalize_text(r.get('doc_name', ''))
        tokens = [t for t in name_norm.split() if len(t) >= 2]
        vol_tokens = [t for t in tokens if re.match(r'^\d+(?:\.\d+)?(?:мл|л|гр|кг)$', t)]
        word_tokens = [t for t in tokens if t not in vol_tokens and len(t) >= 3]
        scored = []
        for _, cat_r in df_clean.iterrows():
            cn = cat_r['_norm']
            w_hits = sum(1 for wt in word_tokens if wt in cn)
            v_hits = sum(1 for vt in vol_tokens if vt in cn)
            if w_hits > 0 or (v_hits > 0 and any(k in cn for k in ["безалкохолн", "бира", "вино", "водка", "чай", "кафе", "чаша", "консуматив"])):
                score = w_hits * 3 + v_hits * 2
                scored.append((score, int(cat_r['_art'])))
        scored.sort(key=lambda x: -x[0])
        for _, art_id in scored[:max_per_row]:
            candidate_ids.add(art_id)
    if not candidate_ids:
        return df_clean
    return df_clean[df_clean['_art'].astype(int).isin(candidate_ids)]


def extract_pack_count_from_name(doc_name):
    s = str(doc_name or "").upper()
    if "4000.5ГР" in s and ("КОСТА" in s or "COSTA" in s):
        return 48, True
    m_caps = re.search(r'\b(\d{1,3})\s*БР\.?\s*[XХ]\s*\d+(?:[.,]\d+)?\s*ГР', s)
    if m_caps and ("КАПС" in s or "КОСТА" in s or "COSTA" in s):
        n = int(m_caps.group(1))
        if 2 <= n <= 200:
            return n, True

    m_multi = re.search(r'МУЛТИПАК\s*(\d+)', s)
    if m_multi:
        n = int(m_multi.group(1))
        if 2 <= n <= 50:
            return n, True

    m_box = re.search(r'[/\(\[\sXХ]\s*(\d+)\s*БР\.?\s*(?:КУТИЯ|ЧУВАЛ|КАШОН|ДИСПЛЕЙ|СТЕК|ПАКЕТ)', s)
    if m_box:
        n = int(m_box.group(1))
        if 2 <= n <= 200:
            return n, True

    m_boxes_in_pack = re.search(r'[XХ]\s*(\d+)\s*КУТИИ\s*В\s*СТЕК', s)
    if m_boxes_in_pack:
        n = int(m_boxes_in_pack.group(1))
        if 2 <= n <= 50:
            return n, True

    m_slash_pack = re.search(r'/\s*[XХ]\s*(\d+)\s*/\s*СТЕК', s)
    if m_slash_pack:
        n = int(m_slash_pack.group(1))
        if 2 <= n <= 50:
            return n, True

    m_1xn = re.search(r'\b1\s*[XХ]\s*(\d+)\b', s)
    if m_1xn:
        n = int(m_1xn.group(1))
        if 2 <= n <= 200:
            return n, True

    m_std_pack = re.search(r'(?:[/\(\[\s]|\b)[XХ]\s*(\d{1,2})(?:[/\)\]\s]|\b)', s)
    if m_std_pack:
        n = int(m_std_pack.group(1))
        if 2 <= n <= 50:
            return n, False

    return 1, False


def apply_unit_conversion(doc_name, art_no, qty, price_no_vat, invoice_bills_packs=False, already_unpacked=False):
    name_norm = normalize_text(doc_name)
    is_bianchi_1kg = (art_no == 1.0) or (("бианчи" in name_norm or "bianchi" in name_norm) and ("1кг" in name_norm or "1000г" in name_norm))
    if is_bianchi_1kg and 0 < qty < 50:
        return round(qty * 140.0, 4), round(price_no_vat / 140.0, 5)

    is_milk_1l = (art_no == 4.0) or ("мляко" in name_norm and ("1л" in name_norm or "1000мл" in name_norm))
    if is_milk_1l and 0 < qty < 15:
        return round(qty * 20.0, 4), round(price_no_vat / 20.0, 5)

    if already_unpacked:
        return qty, price_no_vat

    n_pack, is_explicit_bulk = extract_pack_count_from_name(doc_name)
    if n_pack > 1 and qty > 0:
        if is_explicit_bulk:
            if price_no_vat == 0:
                return round(qty * n_pack, 4), 0.0
            per_piece = price_no_vat / n_pack
            if per_piece >= 0.03:
                return round(qty * n_pack, 4), round(per_piece, 5)
        else:
            if price_no_vat > 0:
                per_piece = price_no_vat / n_pack
                if 0.30 <= per_piece <= 2.50:
                    return round(qty * n_pack, 4), round(per_piece, 5)
            elif price_no_vat == 0 and invoice_bills_packs:
                return round(qty * n_pack, 4), 0.0

    return qty, price_no_vat


def find_best_supplier(extracted_name, extracted_eik, suppliers_list):
    if not suppliers_list:
        return None
    eik_clean = re.sub(r'\D', '', str(extracted_eik or ''))
    if eik_clean == "205840843":
        eik_clean = ""
    if "стео" in str(extracted_name or "").lower():
        extracted_name = ""

    if len(eik_clean) >= 9 and os.path.exists("contragents.xls.xls"):
        try:
            df_c = pd.read_excel("contragents.xls.xls")
            for _, row in df_c.iterrows():
                row_eik = re.sub(r'\D', '', str(row.get('ЕИК', '')).split('.')[0])
                if row_eik == eik_clean:
                    c_name = str(row.get('Контрагент', '')).strip().strip('"')
                    if len(c_name) > 2:
                        extracted_name = c_name
                    break
        except Exception:
            pass

    if len(eik_clean) >= 9:
        for s in suppliers_list:
            s_eik = re.sub(r'\D', '', str(s.get("Bulstat", "") or s.get("EIK", "") or s.get("ContragentBulstat", "")))
            if s_eik and eik_clean in s_eik:
                return s.get("ContragentID")

    if not extracted_name:
        return None
    ext_clean = re.sub(r'\b(еоод|оод|ад|еад|ет|сд|кд|ltd|eood|ood)\b', '', str(extracted_name).lower())
    ext_tokens = set(re.sub(r'[^а-яa-z0-9\s]', ' ', ext_clean).split())
    best_id = None
    best_score = 0.0
    for s in suppliers_list:
        s_name = str(s.get("ContragentName", ""))
        s_clean = re.sub(r'\b(еоод|оод|ад|еад|ет|сд|кд|ltd|eood|ood)\b', '', s_name.lower())
        s_tokens = set(re.sub(r'[^а-яa-z0-9\s]', ' ', s_clean).split())
        if not s_tokens:
            continue
        common = len(ext_tokens & s_tokens) / max(len(ext_tokens), len(s_tokens)) if ext_tokens else 0
        seq = SequenceMatcher(None, ext_clean.strip(), s_clean.strip()).ratio()
        score = 0.6 * common + 0.4 * seq
        if score > best_score and score >= 0.30:
            best_score = score
            best_id = s.get("ContragentID")
    return best_id


def generate_with_fallback(client, contents_list, schema, primary_model=None):
    models_to_try = [
        "gemini-3.1-pro-preview",
        "gemini-3.1-flash-lite-preview",
        "gemini-3-flash-preview",
    ]
    if primary_model and primary_model in models_to_try:
        models_to_try.remove(primary_model)
        models_to_try.insert(0, primary_model)

    last_error = None
    for model_name in models_to_try:
        for attempt in range(3):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents_list,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=0.05,
                    ),
                )
                return response, model_name
            except Exception as e:
                last_error = e
                err_str = str(e)
                if any(k in err_str.lower() for k in ["503", "504", "429", "overloaded", "demand", "deadline", "timeout"]):
                    time.sleep(2 + attempt * 2)
                    continue
                else:
                    break
    raise last_error


if "pending_rule" in st.session_state:
    new_r = st.session_state.pop("pending_rule")
    cur_r = st.session_state.get("rules_text", "")
    updated_r = (cur_r.rstrip() + "\n" + new_r).strip()
    st.session_state["rules_text"] = updated_r
    ok_gh, msg_gh = save_rules_to_github(updated_r)
    st.session_state["gh_status"] = (ok_gh, msg_gh)

with st.sidebar:
    st.header("Настройки")
    secret_key = st.secrets.get("GEMINI_API_KEY", "") if hasattr(st, "secrets") else ""
    api_key = st.text_input("Google Gemini API Key", value=secret_key, type="password")
    selected_ocr_model = st.selectbox(
        "AI модел за четене на фактури",
        options=["gemini-3.1-pro-preview", "gemini-3.1-flash-lite-preview", "gemini-3-flash-preview"],
        index=0
    )
    st.subheader("1. Номенклатура")
    nomen_file = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    df_nomen = None
    if nomen_file is not None:
