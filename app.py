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
    invoice_row_no: int = Field(default=0, description="Row number printed in the first column (N: or №) on the invoice, e.g. 1, 2, 3...")
    doc_name: str = Field(description="Exact product name from the invoice")
    barcode: str = Field(default="", description="Barcode/EAN if printed on invoice, otherwise empty")
    raw_qty: float = Field(description="Quantity printed on the invoice")
    pieces_per_pack: int = Field(default=1, description="Pieces per pack ONLY if billed by box/pack and the unit price on the invoice is for the ENTIRE box/pack (e.g. /X 12/, /X 6/, /X 24/, /12 БР./). If the price on the invoice is already for 1 single piece/bottle, return 1.")
    unit_price_no_vat: float = Field(description="Final unit price WITHOUT VAT for 1 single piece/bottle after all discounts (divide box price by pieces_per_pack if billed by box). Return 0.0 if 100% discount, bonus, or free.")
    net_line_total: float = Field(default=0.0, description="Final net line total WITHOUT VAT printed in the last column (Стойност / Сума) for this row. Return 0.0 if bonus/free/100% discount.")

class InvoiceData(BaseModel):
    supplier_eik: str = Field(default="", description="9-digit EIK / Bulstat of the supplier/seller (ЕИК на доставчика), NEVER the buyer СТЕО 17 (205840843)")
    doc_number: str = Field(description="Invoice or delivery note number")
    supplier_name: str = Field(default="", description="Supplier / issuer company name from the invoice (Доставчик / Изпълнител), NEVER the buyer СТЕО 17")
    currency: str = Field(default="EUR", description="Currency: 'EUR' or 'BGN'")
    rows: list[InvoiceRow]
    doc_date: str = Field(default="", description="Invoice date in YYYY-MM-DD format (e.g. 2026-12-04)")

class CandidateChoice(BaseModel):
    row_index: int
    chosen_art_no: str = Field(description="Exact Art No from the catalog that matches this product, or empty string if no valid match exists")

class CandidateMatchList(BaseModel):
    matches: list[CandidateChoice]

def prepare_file(uploaded_file, max_size=1450):
    if uploaded_file.name.lower().endswith(".pdf"):
        return types.Part.from_bytes(data=uploaded_file.getvalue(), mime_type="application/pdf")
    image = Image.open(uploaded_file)
    if image.mode in ("RGBA", "P"):
        image = image.convert("RGB")
    if max(image.size) > max_size:
        image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=85, optimize=True)
    return types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")

def clean_supplier_prefix(s):
    s = str(s).strip()
    s = re.sub(r'^\d{5,7}\s+', '', s)
    s = re.sub(r'/\s*\d{1,3}\s*(?:[А-Яа-яA-Za-z\.]+)?\s*$', '', s)
    s = re.sub(r'/\s*[XxХх]\s*\d{1,3}\s*/?', ' ', s)
    return s.strip()

def normalize_text(s):
    s = clean_supplier_prefix(s).lower()
    s = s.replace(",", ".")
    s = re.sub(r'\bва\s+б\.', 'бисквити ', s)
    s = re.sub(r'\bб-с\b', 'бисквити ', s)
    s = re.sub(r'\bв-ла\b', 'вафла ', s)
    s = re.sub(r'\bв\.ная\b', 'вафла ная ', s)
    s = re.sub(r'\bпр\s+в\.', 'престиж вафла ', s)
    s = re.sub(r'\bтеч\.шоколад\b', 'течен шоколад ', s)
    s = re.sub(r'\bета\b', 'ети ', s)
    s = re.sub(r'\bкъм\.\b', 'шоколад ', s)
    s = re.sub(r'\bш-д\b', 'шоколад ', s)
    s = re.sub(r'\bб-ти\b', 'бисквити ', s)
    s = re.sub(r'\bб-ки\b', 'бисквити ', s)
    s = re.sub(r'\bкр-н\b', 'кроасан ', s)
    s = re.sub(r'\bваф\.\b', 'вафла ', s)
    replacements = {
        "капи": "cappy", "джой": "joy", "зиро": "zero", "фанта": "fanta",
        "спрайт": "sprite", "кока кола": "coca cola", "кока-кола": "coca cola",
        "швепс": "schweppes", "банка": "банкя", "роса": "rosa",
        "пепси": "pepsi", "миринда": "mirinda", "хейнекен": "heineken",
        "хайнекен": "heineken", "каменица": "kamenitza", "загорка": "zagorka",
        "пиринско": "pirinsko", "шуменско": "shumensko", "ариана": "ariana",
        "старопрамен": "staropramen", "девин": "devin", "велинград": "velingrad",
        "горна баня": "gorna banya", "бейк ролс": "bake rolls",
        "севън дейс": "7 days", "барни": "barni", "тук": "tuc",
        "милка": "milka", "орео": "oreo", "сникърс": "snickers",
        "марс": "mars", "туикс": "twix", "баунти": "bounty",
        "кит кат": "kitkat", "нескафе": "nescafe", "якобс": "jacobs",
        "липтон": "lipton", "нести": "nestea", "лото": "lotto",
        "хелл": "hell", "хел": "hell", "ксиксо": "xixo", "хихо": "xixo",
        "монстър": "monster", "фюзтий": "fuzetea", "чизи": "chizi", "юлкер": "ulker",
        "1.0": "1л", "1.25": "1.25л", "1.20": "1.2л", "1.5": "1.5л", "2.0": "2л",
        "0.75": "750мл", "0.70": "700мл", "0.7": "700мл",
        "0.500": "500мл", "0.50": "500мл", "0.5": "500мл",
        "0.330": "330мл", "0.33": "330мл", "0.250": "250мл", "0.25": "250мл",
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    s = re.sub(r'\b(pet|x\d+|промо|promo|кен|can|бут|бутилка|стек|бф|сан)\b', ' ', s)
    s = re.sub(r'(\d+(?:\.\d+)?)\s*(мл|ml|л|l|гр|г|g|кг|kg|бр)', r'\1\2', s)
    s = re.sub(r'[^а-яa-z0-9\s\.]', ' ', s)
    return " ".join(s.split())

def check_rules_and_barcode(doc_name, barcode, df_nomen, custom_rules):
    name_norm = normalize_text(doc_name)
    raw_lower = str(doc_name).lower().strip()
    clean_lower = clean_supplier_prefix(doc_name).lower()
    barcode_clean = re.sub(r'\D', '', str(barcode or ''))

    for line in custom_rules.splitlines():
        line_s = line.strip()
        if not line_s:
            continue
        m_art = re.search(r'(?:арт\.?\s*(?:№|no|номер)?\s*[:\-]?\s*|->\s*.*?|код\s*)(\d+)\s*$', line_s, re.IGNORECASE)
        if not m_art:
            continue
        art_val = float(m_art.group(1))
        left_part = line_s[:m_art.start()].strip()
        left_part = re.sub(r'^[\-\*•]+\s*', '', left_part)
        left_part = re.sub(r'(?:влиза(?:т)?\s+под|остави|->).*$', '', left_part, flags=re.IGNORECASE).strip()
        if len(left_part) >= 3:
            kw_raw = left_part.lower()
            kw_norm = normalize_text(left_part)
            if (kw_raw in raw_lower) or (kw_raw in clean_lower) or (kw_norm and len(kw_norm) >= 3 and kw_norm in name_norm):
                return art_val, f"[Правило] Арт No {int(art_val)}"

    if ("бианчи" in name_norm or "bianchi" in name_norm) and ("1кг" in name_norm or "1000г" in name_norm or "1 kg" in raw_lower):
        return 1.0, "[Правило] Кафе Бианчи 1кг -> 140 бр. (Арт No 1)"
    if ("мляко" in name_norm) and ("1л" in name_norm or "1 л" in raw_lower or "1000мл" in name_norm) and ("50мл" not in name_norm):
        return 4.0, "[Правило] Мляко 1л -> 20 бр. x 50мл (Арт No 4)"

    if "шато карнобат" in name_norm and ("3л" in name_norm or "3 l" in name_norm):
        return 10.0, "[Правило] Шато Карнобат 3л (Арт No 10)"
    if "сайкъл" in name_norm and ("750" in name_norm or "0.75" in name_norm):
        return 18.0, "[Правило] Вино Сайкъл 750мл (Арт No 18)"
    if "пирин" in name_norm and ("1.2" in name_norm or "1200" in name_norm):
        return 2557.0, "[Правило] Вода Пирин 1.2л"
    if len(barcode_clean) >= 6 and '_bc' in df_nomen.columns:
        bc_matches = df_nomen[df_nomen['_bc'] == barcode_clean]
        if not bc_matches.empty:
            row = bc_matches.iloc[0]
            return float(row['_art']), f"[Баркод] {row['Име на артикул']}"
    return None, None

def apply_unit_conversion(art_no, doc_name, qty, price_no_vat):
    name_norm = normalize_text(doc_name)
    if art_no == 1.0 or (("бианчи" in name_norm or "bianchi" in name_norm) and ("1кг" in name_norm or "1000г" in name_norm)):
        if qty < 50:
            qty = round(qty * 140, 4)
            price_no_vat = round(price_no_vat / 140.0, 4) if price_no_vat > 0 else 0.0
    elif art_no == 4.0 or (("мляко" in name_norm) and ("1л" in name_norm or "1000мл" in name_norm) and ("50мл" not in name_norm)):
        if qty < 15:
            qty = round(qty * 20, 4)
            price_no_vat = round(price_no_vat / 20.0, 4) if price_no_vat > 0 else 0.0
    return qty, price_no_vat

def save_rules_to_github(new_content):
    token = st.secrets.get("GITHUB_TOKEN", "") if hasattr(st, "secrets") else ""
    if not token:
        return False, "Липсва GITHUB_TOKEN в Secrets"
    repo = "sa9026mm/fakturi-import"
    path = "rules.txt"
    url = f"https://api.github.com/repos/{repo}/contents/{path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "fakturi-import-app"
    }
    sha = None
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            sha = data.get("sha")
    except Exception:
        pass
    payload = {
        "message": "Update rules.txt from app",
        "content": base64.b64encode(new_content.encode("utf-8")).decode("utf-8"),
        "branch": "main"
    }
    if sha:
        payload["sha"] = sha
    try:
        req_put = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json"},
            method="PUT"
        )
        with urllib.request.urlopen(req_put, timeout=15) as resp:
            if resp.status in (200, 201):
                return True, "Запазено завинаги в GitHub!"
            return False, f"HTTP {resp.status}"
    except Exception as e:
        return False, str(e)

def find_best_supplier(extracted_name, extracted_eik, suppliers_list):
    if not suppliers_list:
        return None
    eik_clean = re.sub(r'\D', '', str(extracted_eik or ''))
    if eik_clean == "205840843":
        eik_clean = ""
    if "стео 17" in str(extracted_name or "").lower():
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

def make_gemini_client(api_key):
    if str(api_key).startswith("AQ."):
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                api_version="v1alpha",
                headers={"x-goog-api-key": api_key}
            )
        )
    return genai.Client(api_key=api_key)

def generate_with_fallback(api_key, contents_list, schema, prefer_quality=False):
    if prefer_quality:
        models_plan = ["gemini-3-flash-preview", "gemini-3.1-flash-lite"]
    else:
        models_plan = ["gemini-3.1-flash-lite", "gemini-3-flash-preview"]
    last_error = None
    client = make_gemini_client(api_key)
    for model_name in models_plan:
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
            err_str = str(e).lower()
            if "503" in err_str or "429" in err_str or "504" in err_str or "overloaded" in err_str or "deadline" in err_str:
                time.sleep(2)
            continue
    raise last_error

if "pending_rule" in st.session_state:
    new_r = st.session_state.pop("pending_rule")
    cur_r = st.session_state.get("rules_text", "")
    updated_r = (cur_r.rstrip() + "\n" + new_r).strip()
    st.session_state["rules_text"] = updated_r
    ok_gh, msg_gh = save_rules_to_github(updated_r)
    st.session_state["gh_save_status"] = (ok_gh, msg_gh)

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
        st.session_state["gh_save_status"] = (ok_gh, msg_gh)
    if "gh_save_status" in st.session_state:
        ok_gh, msg_gh = st.session_state["gh_save_status"]
        if ok_gh:
            st.success(msg_gh)
        else:
            st.warning(f"Грешка при запис в GitHub: {msg_gh}")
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
        df_clean['_bc'] = df_clean['Баркод'].fillna('').astype(str).str.replace(r'\D', '', regex=True)
        art_to_name = dict(zip(df_clean['_art'], df_clean['Име на артикул']))
        full_catalog_lines = [f"{int(r['_art'])}: {str(r['Име на артикул']).strip()}" for _, r in df_clean.iterrows()]
        full_catalog_text = "\n".join(full_catalog_lines)

        progress_bar = st.progress(0)
        total_files = len(uploaded_images)

        for file_idx, img_file in enumerate(uploaded_images):
            with st.spinner(f"Обработка на документ {file_idx + 1} от {total_files}: {img_file.name}..."):
                content_item = prepare_file(img_file)
                prompt = (
                    "Extract EVERY SINGLE numbered product row from this Bulgarian invoice or receipt in exact order from row 1 to the very last row before the total sum. "
                    "CRITICAL RULES: "
                    "1) COMPLETENESS & NO MERGING: Read EVERY row number printed in the first column (N: or №: 1, 2, 3...) into invoice_row_no. NEVER skip, merge, or drop rows even if adjacent rows have similar names or identical prices (for example: 3 different flavors of Лоакер Тортина 126г, or 2 separate lines of Чио чипс 125г for 10 pcs and 2 pcs, or bonus/gift rows starting with #ПОД. / ПОД. at the bottom). "
                    "2) EXACT QUANTITY & LINE TOTAL: Read the exact quantity from the Кол. / К-во column into raw_qty, and the exact final line amount from the Стойност / Сума column into net_line_total. Verify on every row that raw_qty * unit_price ≈ net_line_total so you never shift a quantity from a neighboring row when intermediate columns (Партида, Срок на годност) are present. "
                    "3) 100% DISCOUNT / BONUS ROWS: If a row has 'Арт. отст % = 100.00' or 'Сума = 0.00' or 'Стойност = 0,00', OR if immediately below a product row there is a separate discount line '100% Търг. Отстъпка' equal to the negative amount of that row (e.g. +11.50 and -11.50), set unit_price_no_vat = 0.0 and net_line_total = 0.0 for that product row, and DO NOT output the discount line as a separate product row. "
                    "4) PACKS / BOXES: If the invoice bills by box/pack and the price column shows the price for the ENTIRE box (e.g. /X 12/, /X 6/, /X 24/, /12 БР./, /X 25/, /X 50/), set pieces_per_pack to that pack count and divide the net box price by pieces_per_pack so unit_price_no_vat is the final net price for 1 SINGLE piece/bottle WITHOUT VAT. "
                    "5) VAT: All line prices on Bulgarian invoices are WITHOUT VAT, so NEVER divide by 1.20. "
                    "6) SUPPLIER: Extract supplier_name and 9-digit supplier_eik of the SELLER/ISSUER (Доставчик / Изпълнител), NEVER the buyer СТЕО 17 (EIK 205840843)."
                )
                try:
                    response, used_model = generate_with_fallback(api_key, [content_item, prompt], InvoiceData, prefer_quality=True)
                    data = json.loads(response.text)
                    rows_data = data.get('rows', [])
                    unmatched_for_ai = []
                    resolved = {}

                    for i, r in enumerate(rows_data):
                        art_no, info_str = check_rules_and_barcode(r.get('doc_name', ''), r.get('barcode', ''), df_clean, custom_rules)
                        if art_no is not None:
                            resolved[i] = (art_no, info_str)
                        else:
                            cleaned_nm = clean_supplier_prefix(r.get('doc_name', ''))
                            unmatched_for_ai.append(f"Row {i}: raw='{r.get('doc_name', '')}' | clean='{cleaned_nm}'")

                    if unmatched_for_ai:
                        rules_hint = f"User custom rules:\n{custom_rules}\n\n" if custom_rules.strip() else ""
                        match_prompt = (
                            "You are an expert Bulgarian retail store catalog matcher. Match each invoice item below to the single best matching Art No from the FULL PRODUCT CATALOG at the bottom.\n"
                            "CRITICAL MATCHING RULES:\n"
                            "1) EXACT WEIGHT / VOLUME PRIORITY: Match exact gram/ml size first! If invoice says 'Б-С ЧЕРНОМОРЕЦ ПОРТ. 120гр', match 'Бисквити Черноморец 120гр' (NOT 250гр bonbons). If invoice says 'ВОДКА ФЛИРТ 0.5л', match plain 'Водка Флирт 500мл / 0.5л' (NEVER 200мл flavored vodka). If invoice says '250 МЛ.', match 250мл (NOT 500мл).\n"
                            "2) TRANSLITERATION & ABBREVIATIONS: Handle Cyrillic/Latin brands and supplier shorthand accurately:\n"
                            "   - 'ХЕЛЛ ЕНЕРГИЙНА НАПИТКА ... 250 МЛ.' -> 'Енергийна напитка Хел 250мл.'\n"
                            "   - 'КСИКСО СТУДЕН ЧАЙ ... 250 МЛ.' (XIXO) -> 'Хихо 250мл.'\n"
                            "   - 'АЙС КОФИ ... 250 МЛ.' -> 'Хел Кафе 250мл.'\n"
                            "   - 'ВА Б.ЕМИ МЛЕЧЕН КРЕМ 180гр' -> 'Еми Млечен Крем 200гр'\n"
                            "   - 'ВА Б.ЛОКУМКИ 150гр' -> 'Суит + Локумки 150гр'\n"
                            "   - 'ВА ГРИЗИНИ ЛИМЕЦ / САЛЦА МАК 220гр' -> 'Гризини Салца Стикс 250гр'\n"
                            "   - 'ГО В-ЛА ЧАЙКА 50гр' -> 'Вафла Чайка 50гр'\n"
                            "   - 'ЕТА СОЛЕТИ ПУКАЩИ' -> 'Солети Ети пукащи'\n"
                            "   - 'ЛИНЦЕР ТЕЧ.ШОКОЛАД 50гр' -> 'Линцер Жилиани 50гр'\n"
                            "   - 'ПР В.НАЯ 8-ца 140гр' -> 'Вафли Ная 6 бр. 140гр'\n"
                            "   - 'ЧИЗИ СОЛЕНИ БИСКВИТИ 65 ГР. /ЮЛКЕР' -> savory crackers Chizi/Cheezy/Ulker (NEVER chocolate!)\n"
                            "   - 'ПИРИН 1.20 Л' -> 'Вода Пирин 1.2л' (Art No 2557)\n"
                            "   - 'ЛОТО МЕГА НУТС 60 ГР.' -> 'Снакс Лото Мега Нутс 60гр' (Art No 387)\n"
                            "   - 'РАКИЯ БУРГАС 63 0.5л' -> plain 'Ракия Бургас 63 500мл' (ONLY match 'Перлова' if invoice explicitly says 'ПЕРЛОВА')\n"
                            "   - 'МОНСТЪР' = 'Monster', 'ФЮЗТИЙ' = 'Fuzetea', 'БЕЙК РОЛС' = 'Bake Rolls', 'СЕВЪН ДЕЙС' = '7 Days', 'МИЛКА' = 'Milka', 'ТУК' = 'TUC', 'БАРНИ' = 'Barni', 'ЧИО' = 'Chio'.\n"
                            "3) CATEGORY SAFETY: NEVER match food/wafers/biscuits/crackers to magazines, newspapers, cigarettes, or chocolate! If no genuine match exists in the catalog, return empty string.\n\n"
                            f"{rules_hint}"
                            "ITEMS TO MATCH:\n" + "\n".join(unmatched_for_ai) + "\n\n"
                            "FULL PRODUCT CATALOG (Art No: Name):\n" + full_catalog_text
                        )
                        try:
                            m_resp, _ = generate_with_fallback(api_key, [match_prompt], CandidateMatchList, prefer_quality=False)
                            m_data = json.loads(m_resp.text)
                            for m in m_data.get('matches', []):
                                r_idx = m.get('row_index')
                                c_art = str(m.get('chosen_art_no', '')).strip()
                                if c_art.isdigit() and float(c_art) in art_to_name:
                                    art_f = float(c_art)
                                    resolved[r_idx] = (art_f, f"[AI] {art_to_name[art_f]}")
                        except Exception:
                            pass

                    import_rows = []
                    for i, r in enumerate(rows_data):
                        raw_q = float(r.get('raw_qty', 1))
                        ppp = float(r.get('pieces_per_pack', 1))
                        price_no_vat = round(float(r.get('unit_price_no_vat', 0.0)), 4)
                        line_tot = float(r.get('net_line_total', 0.0))

                        qty = raw_q * ppp
                        if line_tot > 0 and price_no_vat > 0:
                            calc_total = qty * price_no_vat
                            if abs(calc_total - line_tot) > max(0.05, 0.03 * line_tot):
                                inferred_qty = round(line_tot / price_no_vat)
                                if inferred_qty >= 1 and abs(inferred_qty * price_no_vat - line_tot) <= max(0.05, 0.02 * line_tot):
                                    qty = float(inferred_qty)

                        art_no, match_info = resolved.get(i, (None, "Не е намерен в номенклатурата"))
                        qty, price_no_vat = apply_unit_conversion(art_no, r.get('doc_name', ''), qty, price_no_vat)
                        price_with_vat = round(price_no_vat * 1.20, 4)
                        nom_name = str(art_to_name.get(art_no, "")) if art_no is not None else ""
                        import_rows.append({
                            "№": i + 1,
                            "Артикул": nom_name,
                            "Баркод": r.get('barcode', ''),
                            "Kоличество": qty,
                            "Доставна цена с ДДС": price_with_vat,
                            "Доставна цена без ДДС": price_no_vat,
                            "Валута": data.get('currency', 'EUR'),
                            "Артикулен номер": art_no,
                            "Данъчна група": "",
                            "Мерна ед.": "",
                            "Референтен номер на операцията": "",
                            "Партида": "",
                            "Най-добър до (само за доставка)": "",
                            "_Проверка (Фактура -> Номенклатура)": r.get('doc_name', ''),
                            "_raw_doc_name": r.get('doc_name', '')
                        })
                    st.session_state["processed_docs"].append({
                        "file_name": img_file.name,
                        "doc_number": data.get("doc_number", "0000"),
                        "doc_date": data.get("doc_date", ""),
                        "supplier_name": data.get("supplier_name", ""),
                        "supplier_eik": data.get("supplier_eik", ""),
                        "currency": data.get("currency", "EUR"),
                        "used_model": used_model,
                        "df": pd.DataFrame(import_rows)
                    })
                except Exception as e:
                    st.error(f"Грешка при обработка на {img_file.name}: {e}")
            progress_bar.progress((file_idx + 1) / total_files)

total_docs = len(st.session_state["processed_docs"])
edited_docs_for_bulk = []

for idx, doc in enumerate(st.session_state["processed_docs"]):
    st.subheader(f"Документ {idx + 1}/{total_docs}: Фактура No {doc['doc_number']} ({doc['file_name']})")
    st.caption(f"Разчетен доставчик: '{doc.get('supplier_name', '')}' | ЕИК: '{doc.get('supplier_eik', '')}' | Валута: {doc['currency']} | Модел: {doc['used_model']}")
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
                        cur_q = float(doc["df"].at[r_i, "Kоличество"])
                        cur_p = float(doc["df"].at[r_i, "Доставна цена без ДДС"])
                        new_q, new_p = apply_unit_conversion(chosen_art, raw_doc, cur_q, cur_p)
                        doc["df"].at[r_i, "Kоличество"] = new_q
                        doc["df"].at[r_i, "Доставна цена без ДДС"] = new_p
                        doc["df"].at[r_i, "Доставна цена с ДДС"] = round(new_p * 1.20, 4)
                        clean_kw = clean_supplier_prefix(raw_doc)
                        new_rule = f"- {clean_kw} -> влиза под Арт № {int(chosen_art)}"
                        try:
                            with open("rules.txt", "a", encoding="utf-8") as f:
                                f.write("\n" + new_rule)
                        except Exception:
                            pass
                        st.session_state["pending_rule"] = new_rule
                        st.rerun()

    hide_cols = [
        "_raw_doc_name", "Баркод", "Валута", "Данъчна група", "Мерна ед.",
        "Референтен номер на операцията", "Партида", "Най-добър до (само за доставка)"
    ]
    display_df = doc["df"].drop(columns=hide_cols, errors="ignore").copy()
    if "№" not in display_df.columns:
        display_df.insert(0, "№", range(1, len(display_df) + 1))
    table_height = (len(display_df) + 1) * 36 + 12
    edited_df = st.data_editor(
        display_df,
        num_rows="dynamic",
        hide_index=True,
        disabled=["№"],
        height=table_height,
        key=f"ed_{idx}_{doc['file_name']}",
        use_container_width=True
    )

    full_export_df = doc["df"].copy()
    for col in edited_df.columns:
        if col in full_export_df.columns and len(edited_df) == len(full_export_df):
            full_export_df[col] = edited_df[col].values
    export_df = full_export_df.drop(columns=["№", "_Проверка (Фактура -> Номенклатура)", "_raw_doc_name"], errors="ignore")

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

            edited_docs_for_bulk.append({
                "doc_number": doc["doc_number"],
                "doc_date": doc.get("doc_date", ""),
                "store_id": store_id,
                "reg_id": reg_id,
                "sup_id": sup_id,
                "rows": edited_df.to_dict(orient="records")
            })

            if st.button("Запиши като ЧЕРНОВА в I-CASH", key=f"send_{idx}"):
                ok, res = st.session_state["icash_client"].create_draft_delivery(store_id=store_id, cash_register_id=reg_id, contragent_id=sup_id, doc_number=doc["doc_number"], doc_date=doc.get("doc_date", ""), rows=edited_df.to_dict(orient="records"))
                if ok:
                    st.success(f"Създадена е чернова на доставка No {res['OperationID']} в I-CASH! Добавени редове: {res['added_count']}.")
                    if res["skipped"]:
                        st.warning("Пропуснати редове (без Арт No): " + ", ".join(res["skipped"]))
                else:
                    st.error(res)
    st.divider()

if "icash_client" in st.session_state and len(edited_docs_for_bulk) >= 2:
    st.subheader(f"Масово създаване на чернови в I-CASH ({len(edited_docs_for_bulk)} документа)")
    if st.button(f"Запиши ВСИЧКИ {len(edited_docs_for_bulk)} фактури като отделни ЧЕРНОВИ в I-CASH", type="primary", use_container_width=True):
        bulk_bar = st.progress(0)
        for b_idx, item in enumerate(edited_docs_for_bulk):
            ok, res = st.session_state["icash_client"].create_draft_delivery(
                store_id=item["store_id"],
                cash_register_id=item["reg_id"],
                contragent_id=item["sup_id"],
                doc_number=item["doc_number"],
                doc_date=item["doc_date"],
                rows=item["rows"]
            )
            if ok:
                st.success(f"Документ {b_idx + 1} (Фактура No {item['doc_number']}): Създадена е чернова No {res['OperationID']} в I-CASH! Добавени редове: {res['added_count']}.")
                if res["skipped"]:
                    st.warning(f"Фактура No {item['doc_number']} - пропуснати редове: " + ", ".join(res["skipped"]))
            else:
                st.error(f"Документ {b_idx + 1} (Фактура No {item['doc_number']}): Грешка - {res}")
            bulk_bar.progress((b_idx + 1) / len(edited_docs_for_bulk))
