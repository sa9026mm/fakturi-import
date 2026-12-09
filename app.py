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
from decimal import Decimal, InvalidOperation
from icash_api import ICashClient

st.set_page_config(page_title="Импорт на фактури", layout="wide")
st.title("Автоматичен импорт на фактури")

class InvoiceRow(BaseModel):
    invoice_row_no: int = Field(default=0, description="Sequential row number printed on the invoice (1, 2, 3...) if present")
    doc_name: str = Field(description="Exact product name from the invoice")
    barcode: str = Field(default="", description="Barcode/EAN if printed on invoice, otherwise empty")
    raw_qty: float = Field(description="Quantity printed in the Quantity (К-во / Брой) column on the invoice")
    pieces_per_pack: int = Field(default=1, description="Pieces per pack ONLY if the invoice bills by pack/box AND the unit price printed on the invoice is for the ENTIRE pack/box (e.g. 1 pack of 12 bottles priced at 14.40). If the quantity is already in individual pieces or unit price is for 1 single piece, return 1.")
    unit_price_after_discount: float = Field(description="Final unit price after discounts exactly as printed, without converting VAT. If the printed final price is zero, return 0.0.")
    line_total_after_discount: float = Field(default=0.0, description="Final line amount after discounts exactly as printed, without converting VAT (0.0 if bonus/free)")

class InvoiceData(BaseModel):
    supplier_eik: str = Field(default="", description="9-digit EIK / Bulstat of the supplier (ЕИК на доставчика), NOT the buyer СТЕО 17 (205840843)")
    doc_number: str = Field(description="Invoice or delivery note number")
    supplier_name: str = Field(default="", description="Supplier / issuer company name from the invoice (Доставчик / Изпълнител), NEVER the buyer СТЕО 17")
    currency: str = Field(default="EUR", description="Currency: 'EUR' or 'BGN'")
    invoice_net_total: float = Field(default=0.0, description="Invoice taxable base / total amount excluding VAT (Данъчна основа / обща стойност без ДДС). Return 0 only if it cannot be read.")
    prices_include_vat: bool = Field(default=False, description="True only if the final unit price and line amount columns explicitly include VAT (e.g. 'с ДДС'); otherwise false.")
    rows: list[InvoiceRow]
    doc_date: str = Field(default="", description="Invoice date in YYYY-MM-DD format (e.g. 2026-12-04)")

class CandidateChoice(BaseModel):
    row_index: int
    chosen_art_no: str = Field(description="Exact Art No from nomenclature or empty string if none matches")

class CandidateMatchList(BaseModel):
    matches: list[CandidateChoice]

def normalize_barcode(value):
    """Normalize Excel/CSV barcodes, including numeric cells stored as floats."""
    if pd.isna(value):
        return ""
    if isinstance(value, (int, float)):
        if float(value).is_integer():
            return str(int(value))
        return ""
    text = str(value).strip().replace(" ", "")
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    elif re.fullmatch(r"\d+(?:\.\d+)?[eE][+-]?\d+", text):
        try:
            text = format(Decimal(text), "f").split(".", 1)[0]
        except InvalidOperation:
            return ""
    return re.sub(r"\D", "", text)

def known_art_no(value, df_nomen):
    known = pd.to_numeric(df_nomen.get("Арт №", pd.Series(dtype=float)), errors="coerce")
    try:
        art = float(value)
    except (TypeError, ValueError):
        return False
    return bool((known == art).any())

def save_rules_to_github(new_rules_text):
    token = st.secrets.get("GITHUB_TOKEN", "") if hasattr(st, "secrets") else ""
    if not token:
        return False, "Липсва GITHUB_TOKEN в Secrets"
    repo = "sa9026mm/fakturi-import"
    path = "rules.txt"
    url = f"https://api.github.com/repos/{repo}/contents/{path}"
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
    s = re.sub(r'/\s*(?:x|х)?\s*\d+\s*(?:бр\.?)?\s*/?', ' ', s, flags=re.IGNORECASE)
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
        "монстър": "monster", "фюзтий": "fuzetea", "чизи": "chizi", "юлкер": "ulker",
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
        "0.5": "500мл", "0.33": "330мл", "0.25": "250мл", "0.2": "200мл",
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
    barcode_clean = normalize_barcode(barcode)

    for line in custom_rules.splitlines():
        line_s = line.strip()
        if not line_s:
            continue
        if re.search(r"арт\s*№\s*(?:празен|празно|празна)|оставям\s+(?:го\s+)?празен", line_s, flags=re.I):
            condition = re.split(r"(?:->|→|=|:)", line_s, maxsplit=1)[0].strip().lstrip("-*• ")
            condition = re.sub(r"\s+(?:липсва|няма)\b.*$", "", condition, flags=re.I)
            condition_norm = normalize_text(condition)
            condition_tokens = [t for t in condition_norm.split() if len(t) > 1 and t not in {"на", "за", "в", "от"}]
            if condition_tokens and all(t in name_norm for t in condition_tokens):
                return "", "[Правило] Артикулният номер остава празен"
        m = re.search(r'^-?\s*(.+?)\s*(?:->|→|=|:|влиза\s+под)\s*.*?(\d+)\s*$', line_s, flags=re.IGNORECASE)
        if m:
            kw_raw = m.group(1).lower().strip()
            kw_norm = normalize_text(m.group(1))
            if (kw_raw and (kw_raw in raw_lower or kw_raw in clean_lower)) or (kw_norm and len(kw_norm) >= 4 and kw_norm in name_norm):
                art = float(m.group(2))
                if known_art_no(art, df_nomen):
                    return art, f"[Правило] Арт No {int(art)}"

    is_tea_product = "чай" in name_norm and not any(k in name_norm for k in ["студен", "айс", "ice"])
    if is_tea_product and known_art_no(1003, df_nomen):
        tea_row = df_nomen[pd.to_numeric(df_nomen["Арт №"], errors="coerce") == 1003].iloc[0]
        return 1003.0, f"[Правило] {str(tea_row['Име на артикул']).strip()}"

    if "шато карнобат" in name_norm and ("3л" in name_norm or "3 l" in name_norm):
        if known_art_no(10, df_nomen):
            return 10.0, "[Правило] Шато Карнобат 3л (Арт No 10)"
    if "сайкъл" in name_norm and ("750" in name_norm or "0.75" in name_norm):
        if known_art_no(18, df_nomen):
            return 18.0, "[Правило] Вино Сайкъл 750мл (Арт No 18)"
    if ("бианчи" in name_norm or "bianchi" in name_norm) and ("1кг" in name_norm or "1000г" in name_norm or "1 kg" in name_norm):
        if known_art_no(1, df_nomen):
            return 1.0, "[Правило] Кафе Бианчи 1кг (Арт No 1)"
    if "мляко" in name_norm and ("1л" in name_norm or "1 l" in name_norm or "1000мл" in name_norm):
        if known_art_no(4, df_nomen):
            return 4.0, "[Правило] Мляко 1л -> 20бр x 50мл (Арт No 4)"

    if len(barcode_clean) >= 6 and '_bc' in df_nomen.columns:
        bc_matches = df_nomen[df_nomen['_bc'] == barcode_clean]
        if not bc_matches.empty:
            row = bc_matches.iloc[0]
            return float(row['_art']), f"[Баркод] {row['Име на артикул']}"
    return None, None

def apply_unit_conversion(doc_name, art_no, qty, price_no_vat, nomenclature_name=""):
    # Keep invoice quantity and unit price exactly as printed. Catalog package
    # descriptions must never rewrite accounting values from the invoice.
    return qty, price_no_vat

def infer_invoice_price_basis(rows_data, invoice_net_total, fallback_includes_vat=False):
    """Use printed line totals vs the printed tax base to resolve VAT basis.

    The model's VAT guess is unreliable on invoices whose unit-price heading
    omits the words "с ДДС". The raw unit prices remain untouched; this only
    determines which of the two destination price columns receives that value.
    """
    try:
        tax_base = float(invoice_net_total or 0)
        line_sum = sum(float(r.get("line_total_after_discount", 0) or 0) for r in rows_data)
        if tax_base <= 0 or line_sum <= 0:
            return bool(fallback_includes_vat)
        tolerance = max(0.10, tax_base * 0.005)
        matches_net = abs(line_sum - tax_base) <= tolerance
        matches_gross = abs((line_sum / 1.20) - tax_base) <= tolerance
        if matches_net != matches_gross:
            return matches_gross
    except (TypeError, ValueError):
        pass
    return bool(fallback_includes_vat)

def ai_match_is_plausible(invoice_name, catalog_name):
    """Reject AI matches that change a meaningful brand or package size."""
    def size_keys(text):
        found = set()
        for value, unit in re.findall(r"(\d+(?:[.,]\d+)?)\s*(кг|kg|г|гр|g|мл|ml|л|l)", normalize_text(text)):
            number = float(value.replace(",", "."))
            unit = unit.lower()
            if unit in {"кг", "kg"}:
                number *= 1000
            elif unit in {"л", "l"}:
                number *= 1000
            found.add(round(number, 3))
        return found

    source_sizes, catalog_sizes = size_keys(invoice_name), size_keys(catalog_name)
    if source_sizes and catalog_sizes and source_sizes.isdisjoint(catalog_sizes):
        return False
    stop = {
        "вода", "мин", "минерална", "трапезна", "газирана", "газ", "напитка",
        "сок", "натурален", "кен", "стъкло", "бутилка", "каса", "бр", "брой",
        "кутия", "пакет", "опаковка", "и", "с", "на", "от", "за", "x", "х",
        "л", "мл", "kg", "кг", "г", "гр", "g", "ml", "бр.",
    }
    def distinctive(text):
        tokens = set(re.findall(r"[a-zа-я]+", normalize_text(text)))
        return {t for t in tokens if t not in stop and not t.isdigit()}
    source_tokens, catalog_tokens = distinctive(invoice_name), distinctive(catalog_name)
    if source_tokens and catalog_tokens and source_tokens.isdisjoint(catalog_tokens):
        return False
    return True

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
                row_str = " ".join(str(v) for v in row.values)
                if eik_clean in re.sub(r'\D', '', row_str):
                    for col in df_c.columns:
                        val = str(row[col]).strip()
                        if len(val) > 3 and not val.isdigit() and ("еоод" in val.lower() or "оод" in val.lower() or "ад" in val.lower()):
                            extracted_name = val
                            break
                    break
        except Exception:
            pass
    if len(eik_clean) >= 9:
        for s in suppliers_list:
            s_eik = re.sub(r'\D', '', str(s.get("Bulstat", "") or s.get("EIK", "") or s.get("ContragentBulstat", "")))
            if s_eik and (s_eik == eik_clean or s_eik.endswith(eik_clean)):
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

def generate_with_fallback(client, contents_list, schema):
    models_to_try = ["gemini-3.1-flash-lite", "gemini-3-flash-preview"]
    last_error = None
    for model_name in models_to_try:
        for attempt in range(2):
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
                    time.sleep(2)
                    continue
                else:
                    break
    raise last_error

def response_to_dict(response):
    """Use Gemini's parsed schema result when available, with JSON text fallback."""
    parsed = getattr(response, "parsed", None)
    if parsed is not None:
        if hasattr(parsed, "model_dump"):
            return parsed.model_dump()
        if isinstance(parsed, dict):
            return parsed
    response_text = getattr(response, "text", None)
    if not response_text:
        raise ValueError("Gemini върна празен отговор.")
    return json.loads(response_text)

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
    st.subheader("1. Номенклатура")
    nomen_file = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    df_nomen = None
    if nomen_file is not None:
        df_nomen = pd.read_csv(nomen_file) if nomen_file.name.endswith(".csv") else pd.read_excel(nomen_file)
        st.success(f"Заредени {len(df_nomen)} артикула от {nomen_file.name}")
    elif os.path.exists("nomenklatura.csv"):
        df_nomen = pd.read_csv("nomenklatura.csv")
        st.info(f"Използва се локален nomenklatura.csv ({len(df_nomen)} артикула)")
    elif os.path.exists("nomenklatura.xls"):
        df_nomen = pd.read_excel("nomenklatura.xls")
        st.info(f"Използва се локален nomenklatura.xls ({len(df_nomen)} артикула)")
    elif os.path.exists("nomenklatura.xlsx"):
        df_nomen = pd.read_excel("nomenklatura.xlsx")
        st.info(f"Използва се локален nomenklatura.xlsx ({len(df_nomen)} артикула)")

    st.subheader("2. Специални правила (Памет)")
    if "rules_text" not in st.session_state:
        if os.path.exists("rules.txt"):
            with open("rules.txt", "r", encoding="utf-8") as f:
                st.session_state["rules_text"] = f.read()
        else:
            st.session_state["rules_text"] = ""
    custom_rules = st.text_area("Правила за съответствия и изключения:", key="rules_text", height=160)
    if st.button("Запази правилата завинаги", use_container_width=True):
        try:
            with open("rules.txt", "w", encoding="utf-8") as f:
                f.write(custom_rules)
        except Exception:
            pass
        ok_gh, msg_gh = save_rules_to_github(custom_rules)
        st.session_state["gh_status"] = (ok_gh, msg_gh)
    if "gh_status" in st.session_state:
        ok_s, msg_s = st.session_state["gh_status"]
        if ok_s:
            st.success(msg_s)
        else:
            st.warning(msg_s)
    st.download_button("Изтегли обновения rules.txt", data=custom_rules.encode("utf-8"), file_name="rules.txt", mime="text/plain")

    st.divider()
    st.subheader("3. Връзка с I-CASH (Чернова)")
    icash_url = st.text_input("I-CASH API URL", value="https://v4.icash.bg/clientapi/v1")
    icash_api_key = st.secrets.get("ICASH_API_KEY", "") if hasattr(st, "secrets") else ""
    icash_secret = st.secrets.get("ICASH_SECRET_KEY", "") if hasattr(st, "secrets") else ""
    icash_stock = st.secrets.get("ICASH_STOCK_ID", "") if hasattr(st, "secrets") else ""
    icash_user = st.secrets.get("ICASH_USER_ID", "2") if hasattr(st, "secrets") else "2"

    if st.button("Свържи се с I-CASH"):
        if not (icash_api_key and icash_secret and icash_stock):
            st.error("Липсват I-CASH ключовете в Secrets!")
        else:
            try:
                client_ic = ICashClient(icash_url, icash_api_key, icash_secret, icash_stock, icash_user)
                ok, info = client_ic.login()
                if ok:
                    st.session_state["icash_client"] = client_ic
                    st.session_state["icash_stores"] = info.get("stores", {})
                    st.session_state["icash_registers"] = info.get("cashRegisters", [])
                    st.session_state["icash_suppliers"] = client_ic.get_suppliers()
                    st.success("Успешна връзка с I-CASH!")
                else:
                    st.error(f"Грешка при вход: {info}")
            except Exception as e:
                st.error(f"Грешка при връзка с {icash_url}: {e}")

if "processed_docs" not in st.session_state:
    st.session_state["processed_docs"] = []

nomen_options = []
nomen_lookup = {}
if df_nomen is not None:
    df_tmp = df_nomen.copy()
    df_tmp['_art'] = pd.to_numeric(df_tmp['Арт №'], errors='coerce')
    df_tmp = df_tmp.dropna(subset=['_art'])
    for _, r in df_tmp.iterrows():
        art_int = int(r['_art'])
        nm = str(r['Име на артикул']).strip()
        label = f"{art_int} - {nm}"
        nomen_options.append(label)
        nomen_lookup[label] = (float(art_int), nm)

uploaded_images = st.file_uploader("Качете снимки или PDF на фактури (може и няколко наведнъж)", type=["jpg", "jpeg", "png", "webp", "pdf"], accept_multiple_files=True)

if st.button("Генерирай файлове за импорт", type="primary"):
    if not api_key:
        st.error("Моля, въведете вашия Gemini API Key в лявото меню!")
    elif df_nomen is None:
        st.error("Моля, качете файла с номенклатурата в лявото меню!")
    elif not uploaded_images:
        st.warning("Моля, качете поне една снимка или PDF на фактура!")
    else:
        st.session_state["processed_docs"] = []
        df_clean = df_nomen.copy()
        df_clean['_art'] = pd.to_numeric(df_clean['Арт №'], errors='coerce')
        df_clean = df_clean.dropna(subset=['_art'])
        df_clean['_bc'] = df_clean['Баркод'].map(normalize_barcode)
        art_to_name = dict(zip(df_clean['_art'], df_clean['Име на артикул']))
        full_catalog_lines = [f"{int(r['_art'])}: {str(r['Име на артикул']).strip()}" for _, r in df_clean.iterrows()]
        full_catalog_str = "\n".join(full_catalog_lines)

        client = genai.Client(api_key=api_key, http_options=types.HttpOptions(api_version="v1alpha"))
        progress_bar = st.progress(0)
        status_text = st.empty()
        total_files = len(uploaded_images)

        for file_idx, img_file in enumerate(uploaded_images):
            status_text.text(f"Обработка на документ {file_idx + 1} от {total_files}: {img_file.name}...")
            with st.spinner(f"Обработка на {img_file.name} ({file_idx + 1}/{total_files})..."):
                content_item = prepare_file(img_file)
                prompt = """Extract ALL product rows sequentially from this Bulgarian invoice or receipt from row 1 to the very last row before totals.
CRITICAL RULES:
1) SEQUENTIAL COMPLETENESS: Read EVERY numbered row in order (invoice_row_no = 1, 2, 3...) without skipping, merging, or duplicating rows, even if two rows have similar names or identical prices. Include bonus/gift rows as product rows.
2) EMPTY/ZERO PRICE CELLS ARE ZERO, NOT COPIED: Read each row's own printed values strictly on its horizontal line. If its final unit price or line amount is visibly 0.0000, set unit_price_after_discount = 0.0 and line_total_after_discount = 0.0. If the price/amount cells are blank, do NOT copy values from adjacent rows or same-product rows. Keep the printed quantity even when the row is free; never change a positive quantity to zero just because its price is zero.
3) ROW ALIGNMENT: Read column headings first and match every value to its own horizontal row, including invoices photographed at an angle. Extract each printed row once in order and set invoice_row_no to its printed row number. Never omit a row because its price or amount is blank; keep its printed quantity and use price 0 only when the price cell is blank or explicitly zero. Do not repair or change quantities/prices to make totals agree.
4) DISCOUNTS & 100% BONUS LINES:
   - If a line has 'Арт. отст %' = 100.00 or final 'Сума' = 0.000, or is immediately followed by a separate line '100% Търг. Отстъпка' with a negative amount canceling the item's value, set unit_price_after_discount = 0.0 and line_total_after_discount = 0.0, and DO NOT output the discount line as a separate product!
   - Use the printed final unit price after discount when present. Do not subtract a discount a second time.
5) QUANTITY & PRICE: Copy the printed quantity and final unit price exactly. Always set pieces_per_pack=1; do not expand cases, boxes, packs, or catalog units. Do not divide or multiply a price. Keep the invoice's printed decimal precision.
6) VAT HANDLING: Return the final unit price and line amount exactly as printed, without VAT conversion. invoice_net_total is the printed taxable base. The app will use line totals versus that base only to identify which destination price column corresponds to the raw invoice price; never alter the raw invoice price.
7) SUPPLIER: Always extract the SELLER/ISSUER company name and 9-digit EIK from the top header (NEVER the buyer 'СТЕО 17 ЕООД' or EIK '205840843')."""
                try:
                    response, used_model = generate_with_fallback(client, [content_item, prompt], InvoiceData)
                    data = response_to_dict(response)
                    rows_data = data.get('rows', [])
                    invoice_net_total = float(data.get('invoice_net_total', 0.0) or 0.0)
                    # Preserve extraction order and reject silent row loss: the model
                    # must provide printed row numbers, and gaps are surfaced below.
                    numbered_rows = [int(r.get('invoice_row_no', 0) or 0) for r in rows_data]
                    row_number_warning = ""
                    if numbered_rows and all(n > 0 for n in numbered_rows) and len(set(numbered_rows)) == len(numbered_rows):
                        rows_data = [r for _, r in sorted(zip(numbered_rows, rows_data), key=lambda pair: pair[0])]
                    elif any(n > 0 for n in numbered_rows) and len(set(numbered_rows)) != len(numbered_rows):
                        row_number_warning = "Открити са повторени номера на редове."
                    prices_include_vat = infer_invoice_price_basis(
                        rows_data, invoice_net_total, data.get('prices_include_vat', False)
                    )
                    vat_divisor = 1.20 if prices_include_vat else 1.0
                    row_number_gaps = []
                    if numbered_rows and all(n > 0 for n in numbered_rows):
                        row_number_gaps = sorted(set(range(1, max(numbered_rows) + 1)) - set(numbered_rows))
                        if row_number_gaps:
                            row_number_warning = "Възможно е да липсва ред № " + ", ".join(map(str, row_number_gaps)) + "."
                    elif not any(n > 0 for n in numbered_rows):
                        row_number_warning = "Номерата на редовете не се разчитат автоматично; провери броя редове спрямо фактурата."
                    unmatched_for_ai = []
                    resolved = {}
                    for i, r in enumerate(rows_data):
                        art_no, info_str = check_rules_and_barcode(r.get('doc_name', ''), r.get('barcode', ''), df_clean, custom_rules)
                        if art_no is not None:
                            resolved[i] = (art_no, info_str)
                        else:
                            cleaned_nm = clean_invoice_item_name(r.get('doc_name', ''))
                            unmatched_for_ai.append(f"Row {i}: raw='{r.get('doc_name', '')}' | clean='{cleaned_nm}'")

                    if unmatched_for_ai:
                        rules_hint = f"\nUser custom rules:\n{custom_rules}\n" if custom_rules.strip() else ""
                        match_prompt = f"""You are a Bulgarian retail store inventory expert. Match each invoice item to the SINGLE best matching Art No from the full store nomenclature below.
MATCHING RULES:
1) Match the same brand first. Never substitute one water brand for another (e.g. Трапезна вода „Сердика“ is not Минерална вода „Горна Баня“), even when size and price look similar. If the brand is unclear or different, return empty string.
2) Match EXACT volume/weight (e.g. 0.5л = 500мл, NEVER match 0.5л to 1.5л or 5л; NEVER match 250мл energy drink to 500мл; NEVER match 120г biscuits to 250г candy).
3) Match exact flavor/type: NEVER match plain vodka ('ВОДКА ФЛИРТ 0.5л') to flavored vodka ('зелена ябълка'). NEVER match savory biscuits/crackers ('ЧИЗИ СОЛЕНИ БИСКВИТИ') to chocolate! NEVER match food/drinks to magazines, newspapers, cigarettes, or detergents.
4) Transliterate equivalent Cyrillic/Latin brand names accurately: ХЕЛЛ/HELL -> Хел, КСИКСО/XIXO -> Хихо, МОНСТЪР/MONSTER -> Monster, ФЮЗТИЙ/FUZETEA -> Fuzetea, ЧИЗИ/ЮЛКЕР -> Чизи/Ulker, ЛОТО -> Lotto, ЛОАКЕР -> Loacker, МИЛКА -> Milka, БББ -> BBB.
5) If no exact brand, size, and product type match exists in the nomenclature, return empty string "" so the user can choose manually.
{rules_hint}
Full Store Nomenclature (Art No: Name):
{full_catalog_str}

Invoice Items to Match:
""" + "\n".join(unmatched_for_ai)
                        try:
                            m_resp, _ = generate_with_fallback(client, [match_prompt], CandidateMatchList)
                            m_data = response_to_dict(m_resp)
                            for m in m_data.get('matches', []):
                                r_idx = int(m.get('row_index', -1))
                                c_art = str(m.get('chosen_art_no', '')).strip()
                                if (0 <= r_idx < len(rows_data) and c_art.isdigit()
                                        and float(c_art) in art_to_name
                                        and ai_match_is_plausible(rows_data[r_idx].get('doc_name', ''), art_to_name[float(c_art)])):
                                    art_f = float(c_art)
                                    resolved[r_idx] = (art_f, f"[AI] {art_to_name[art_f]}")
                        except Exception:
                            pass

                    import_rows = []
                    for i, r in enumerate(rows_data):
                        raw_q = float(r.get('raw_qty', 1))
                        qty = raw_q
                        invoice_price = float(r.get('unit_price_after_discount', 0.0) or 0.0)
                        invoice_line_total = float(r.get('line_total_after_discount', 0.0) or 0.0)
                        computed_line_total = raw_q * invoice_price
                        math_tolerance = max(0.02, abs(invoice_line_total) * 0.01)
                        line_check = "Съвпада" if abs(computed_line_total - invoice_line_total) <= math_tolerance else "Провери количество/цена"
                        # The source price is retained in its own visible column.
                        # No package-size or VAT operation is applied to that value.
                        price_no_vat = invoice_price / vat_divisor
                        price_with_vat = invoice_price if prices_include_vat else invoice_price * 1.20

                        art_no, match_info = resolved.get(i, (None, "Не е намерен в номенклатурата"))
                        qty_before_conversion = qty
                        price_before_conversion = invoice_price
                        nom_name = str(art_to_name.get(art_no, "")) if art_no is not None else ""
                        import_rows.append({
                            "№": i + 1,
                            "Артикул": nom_name,
                            "Баркод": r.get('barcode', ''),
                            "Kоличество": qty,
                            "Ед. цена от фактурата": invoice_price,
                            "Проверка количество × цена": line_check,
                            "Доставна цена с ДДС": round(price_with_vat, 5),
                            "Доставна цена без ДДС": round(price_no_vat, 5),
                            "Валута": data.get('currency', 'EUR'),
                            "Артикулен номер": art_no,
                            "Данъчна група": "",
                            "Мерна ед.": "",
                            "Референтен номер на операцията": "",
                            "Партида": "",
                            "Най-добър до (само за доставка)": "",
                            "_Проверка (Фактура -> Номенклатура)": r.get('doc_name', ''),
                            "_raw_doc_name": r.get('doc_name', ''),
                            "_qty_before_conversion": qty_before_conversion,
                            "_price_before_conversion": price_before_conversion
                        })
                    st.session_state["processed_docs"].append({
                        "file_name": img_file.name,
                        "doc_number": data.get("doc_number", "0000"),
                        "doc_date": data.get("doc_date", ""),
                        "supplier_name": data.get("supplier_name", ""),
                        "supplier_eik": data.get("supplier_eik", ""),
                        "currency": data.get("currency", "EUR"),
                        "used_model": used_model,
                        "row_number_gaps": row_number_gaps,
                        "row_number_warning": row_number_warning,
                        "df": pd.DataFrame(import_rows)
                    })
                except Exception as e:
                    st.error(f"Грешка при обработка на {img_file.name}: {e}")
            progress_bar.progress((file_idx + 1) / total_files)
        status_text.text("Всички документи са обработени!")

docs_list = st.session_state["processed_docs"]
edited_dfs_map = {}
selected_suppliers_map = {}

for idx, doc in enumerate(docs_list):
    st.subheader(f"Документ {idx + 1}/{len(docs_list)}: Фактура No {doc['doc_number']} ({doc['file_name']})")
    st.caption(f"Валута: {doc['currency']} | Модел: {doc['used_model']} | Разчетен доставчик: '{doc.get('supplier_name', '')}' | ЕИК: '{doc.get('supplier_eik', '')}'")
    st.caption("„Ед. цена от фактурата“ е преписана без промяна. Колоните с/без ДДС са за импорта. Проверката на реда сравнява количество × единична цена със стойността във фактурата.")
    if doc.get("row_number_warning"):
        st.warning(doc["row_number_warning"] + " Провери оригиналната снимка и редовете преди износ.")
    if nomen_options and not doc["df"].empty:
        with st.container(border=True):
            st.markdown("**Бързо търсене в номенклатурата и запомняне занапред:**")
            c1, c2, c3 = st.columns([2, 3, 1.3])
            row_labels = [f"Ред {i+1}: {doc['df'].at[i, '_raw_doc_name']}" for i in range(len(doc["df"]))]
            with c1:
                sel_row_label = st.selectbox("1. Избери ред от фактурата", options=row_labels, key=f"sel_row_{idx}")
            with c2:
                sel_nomen_label = st.selectbox("2. Търси по име или Арт No", options=nomen_options, index=None, placeholder="Напиши част от име или номер...", key=f"sel_nom_{idx}")
            with c3:
                st.write("")
                st.write("")
                if st.button("Приложи и запомни", key=f"apply_mem_{idx}", use_container_width=True):
                    if sel_nomen_label:
                        r_i = row_labels.index(sel_row_label)
                        chosen_art, chosen_name = nomen_lookup[sel_nomen_label]
                        raw_doc = doc["df"].at[r_i, "_raw_doc_name"]
                        doc["df"].at[r_i, "Артикулен номер"] = chosen_art
                        doc["df"].at[r_i, "Артикул"] = chosen_name
                        doc["df"].at[r_i, "_Проверка (Фактура -> Номенклатура)"] = raw_doc
                        new_rule = f"- {raw_doc} -> влиза под Арт № {int(chosen_art)}"
                        try:
                            with open("rules.txt", "a", encoding="utf-8") as f:
                                f.write("\n" + new_rule)
                        except Exception:
                            pass
                        st.session_state["pending_rule"] = new_rule
                        st.rerun()

    hide_cols = [
        "_raw_doc_name", "_qty_before_conversion", "_price_before_conversion",
        "Баркод", "Валута", "Данъчна група", "Мерна ед.",
        "Референтен номер на операцията", "Партида", "Най-добър до (само за доставка)"
    ]
    display_df = doc["df"].drop(columns=hide_cols, errors="ignore").copy()
    if "№" not in display_df.columns:
        display_df.insert(0, "№", range(1, len(display_df) + 1))
    table_height = max(140, (len(display_df) + 1) * 36 + 12)
    edited_df = st.data_editor(
        display_df,
        num_rows="dynamic",
        hide_index=True,
        disabled=["№", "Ед. цена от фактурата", "Проверка количество × цена"],
        height=table_height,
        key=f"ed_{idx}_{doc['file_name']}",
        use_container_width=True
    )
    edited_dfs_map[idx] = edited_df

    full_export_df = doc["df"].copy()
    for col in edited_df.columns:
        if col in full_export_df.columns and len(edited_df) == len(full_export_df):
            full_export_df[col] = edited_df[col].values
    export_df = full_export_df.drop(columns=["№", "Ед. цена от фактурата", "Проверка количество × цена", "_Проверка (Фактура -> Номенклатура)", "_raw_doc_name", "_qty_before_conversion", "_price_before_conversion"], errors="ignore")

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        export_df.to_excel(writer, index=False)
    st.download_button(f"Изтегли Import_{doc['doc_number']}.xlsx", data=output.getvalue(), file_name=f"Import_{doc['doc_number']}.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key=f"dl_{idx}_{doc['file_name']}")

    if "icash_client" in st.session_state:
        with st.expander(f"Изпрати Фактура {doc['doc_number']} като ЧЕРНОВА в I-CASH", expanded=True):
            stores = st.session_state.get("icash_stores", {})
            registers = st.session_state.get("icash_registers", [])
            suppliers = st.session_state.get("icash_suppliers", [])
            col1, col2, col3 = st.columns(3)
            with col1:
                store_id = st.selectbox("Обект / Склад", options=list(stores.keys()), format_func=lambda k: f"{k} - {stores[k]}", key=f"st_{idx}")
            with col2:
                reg_opts = [r["id"] for r in registers]
                reg_map = {r["id"]: r["value"] for r in registers}
                reg_id = st.selectbox("Каса / Устройство", options=reg_opts, format_func=lambda k: f"{k} - {reg_map.get(k, '')}", key=f"rg_{idx}")
            with col3:
                sup_opts = [None] + [s["ContragentID"] for s in suppliers]
                sup_map = {s["ContragentID"]: s["ContragentName"] for s in suppliers}
                auto_sup_id = find_best_supplier(doc.get("supplier_name", ""), doc.get("supplier_eik", ""), suppliers)
                default_sup_idx = sup_opts.index(auto_sup_id) if auto_sup_id in sup_opts else 0
                sup_id = st.selectbox("Доставчик (автоматично или по избор)", options=sup_opts, index=default_sup_idx, format_func=lambda k: "Без избран доставчик" if k is None else f"{sup_map.get(k, '')}", key=f"sp_{idx}")
            selected_suppliers_map[idx] = (store_id, reg_id, sup_id)

            if st.button(f"Запиши Фактура {doc['doc_number']} като ЧЕРНОВА в I-CASH", key=f"send_{idx}"):
                ok, res = st.session_state["icash_client"].create_draft_delivery(store_id=store_id, cash_register_id=reg_id, contragent_id=sup_id, doc_number=doc["doc_number"], doc_date=doc.get("doc_date", ""), rows=edited_df.to_dict(orient="records"))
                if ok:
                    st.success(f"Създадена е чернова на доставка No {res['OperationID']} в I-CASH! Добавени редове: {res['added_count']}.")
                    if res["skipped"]:
                        st.warning("Пропуснати редове (без Арт No): " + ", ".join(res["skipped"]))
                else:
                    st.error(res)
    st.divider()

if len(docs_list) >= 2 and "icash_client" in st.session_state:
    st.subheader(f"Масово изпращане към I-CASH ({len(docs_list)} документа)")
    if st.button(f"Запиши ВСИЧКИ {len(docs_list)} фактури като отделни ЧЕРНОВИ в I-CASH", type="primary", use_container_width=True, key="send_all_icash"):
        for idx, doc in enumerate(docs_list):
            st_id, rg_id, sp_id = selected_suppliers_map[idx]
            ed_df = edited_dfs_map[idx]
            ok, res = st.session_state["icash_client"].create_draft_delivery(
                store_id=st_id,
                cash_register_id=rg_id,
                contragent_id=sp_id,
                doc_number=doc["doc_number"],
                doc_date=doc.get("doc_date", ""),
                rows=ed_df.to_dict(orient="records")
            )
            if ok:
                st.success(f"Документ {idx + 1} (Фактура No {doc['doc_number']}): Създадена чернова No {res['OperationID']} ({res['added_count']} реда).")
                if res["skipped"]:
                    st.warning(f"Документ {idx + 1} пропуснати редове (без Арт No): " + ", ".join(res["skipped"]))
            else:
                st.error(f"Документ {idx + 1} (Фактура No {doc['doc_number']}): {res}")
