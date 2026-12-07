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
    invoice_row_no: int = Field(default=0, description="Row number from column N/№ on the invoice (1, 2, 3...)")
    doc_name: str = Field(description="Exact product name from the invoice")
    barcode: str = Field(default="", description="Barcode/EAN if printed on invoice, otherwise empty")
    raw_qty: float = Field(description="Quantity on the invoice (number of cartons/packs if billed by carton, or pieces if billed by piece)")
    pieces_per_pack: int = Field(default=1, description="Pieces per pack ONLY if billed by carton/pack AND unit_price_no_vat is the price of the WHOLE carton/pack (e.g. '/X 6/', '/X 12/', '/12 БР./'). If unit_price_no_vat is already for 1 single bottle/piece, return 1!")
    unit_price_no_vat: float = Field(description="Net unit price WITHOUT VAT for 1 single piece after all discounts. If billed by carton and price is per carton, divide carton price by pieces_per_pack. Return 0.0 if bonus/free or 100% discount.")
    net_line_total: float = Field(default=0.0, description="Final net line total WITHOUT VAT for this row from the invoice (e.g. Стойност / Сума). Return 0.0 if bonus/free.")

class InvoiceData(BaseModel):
    supplier_eik: str = Field(default="", description="9-digit EIK / Bulstat of the supplier (ЕИК на доставчика), NOT the buyer СТЕО 17 (205840843)")
    doc_number: str = Field(description="Invoice or delivery note number")
    supplier_name: str = Field(default="", description="Supplier / issuer company name from the invoice (Доставчик / Изпълнител), NOT the buyer СТЕО 17")
    currency: str = Field(default="EUR", description="Currency: 'EUR' or 'BGN'")
    rows: list[InvoiceRow]
    doc_date: str = Field(default="", description="Invoice date in YYYY-MM-DD format (e.g. 2026-12-04)")

class CandidateChoice(BaseModel):
    row_index: int
    chosen_art_no: str = Field(description="Exact Art No from candidates or empty string if none matches")

class CandidateMatchList(BaseModel):
    matches: list[CandidateChoice]

def save_rules_to_github(new_content):
    token = st.secrets.get("GITHUB_TOKEN", "") if hasattr(st, "secrets") else ""
    if not token:
        return False, "Липсва GITHUB_TOKEN в Secrets"
    repo = "sa9026mm/fakturi-import"
    path = "rules.txt"
    url = f"https://api.github.com/repos/{repo}/contents/{path}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "Streamlit-App",
        "Content-Type": "application/json"
    }
    sha = None
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            info = json.loads(resp.read().decode("utf-8"))
            sha = info.get("sha")
    except Exception:
        pass

    payload = {
        "message": "Auto-update rules.txt from Streamlit app",
        "content": base64.b64encode(new_content.encode("utf-8")).decode("utf-8")
    }
    if sha:
        payload["sha"] = sha
    try:
        req_put = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="PUT")
        with urllib.request.urlopen(req_put, timeout=15) as resp:
            return True, "Запазено завинаги в GitHub!"
    except Exception as e:
        return False, f"Грешка при запис в GitHub: {e}"

def prepare_file(uploaded_file, max_size=1350):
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

def clean_supplier_code_and_pack(s):
    txt = str(s).strip()
    txt = re.sub(r'^\d{5,8}\s+', '', txt)
    txt = re.sub(r'\s*/\s*\d{1,3}\s*$', '', txt)
    txt = re.sub(r'\s*/\s*[xх]\s*\d{1,3}\s*/?\s*(?:бф|бр\.?)?\s*$', '', txt, flags=re.IGNORECASE)
    txt = re.sub(r'\s*/\s*\d{1,3}\s*бр\.?\s*/?\s*$', '', txt, flags=re.IGNORECASE)
    txt = re.sub(r'^ва\s+б\.', 'бисквити ', txt, flags=re.IGNORECASE)
    txt = re.sub(r'^ва\s+', '', txt, flags=re.IGNORECASE)
    txt = re.sub(r'^го\s+в-ла\s+', 'вафла ', txt, flags=re.IGNORECASE)
    txt = re.sub(r'^пр\s+в\.', 'престиж вафла ', txt, flags=re.IGNORECASE)
    txt = re.sub(r'^пр\s+', 'престиж ', txt, flags=re.IGNORECASE)
    txt = re.sub(r'^б-с\s+', 'бисквити ', txt, flags=re.IGNORECASE)
    txt = re.sub(r'\bв-ла\b', 'вафла', txt, flags=re.IGNORECASE)
    txt = re.sub(r'\bтеч\.\s*шоколад\b', 'течен шоколад', txt, flags=re.IGNORECASE)
    return txt.strip()

def extract_pack_multiplier(doc_name):
    s = str(doc_name)
    m = re.search(r'/\s*[xх]\s*(\d{1,3})\s*/?', s, flags=re.IGNORECASE)
    if m:
        val = int(m.group(1))
        if 2 <= val <= 100:
            return val
    m2 = re.search(r'/\s*(\d{1,3})\s*бр\.?\s*/?', s, flags=re.IGNORECASE)
    if m2:
        val = int(m2.group(1))
        if 2 <= val <= 100:
            return val
    return 1

def normalize_text(s):
    s = clean_supplier_code_and_pack(s).lower()
    s = s.replace(",", ".")
    replacements = {
        "капи": "cappy", "джой": "joy", "зиро": "zero", "фанта": "fanta",
        "спрайт": "sprite", "кока кола": "coca cola", "кока-кола": "coca cola",
        "швепс": "schweppes", "банка": "банкя", "роса": "rosa",
        "пепси": "pepsi", "миринда": "mirinda", "хейнекен": "heineken",
        "хайнекен": "heineken", "каменица": "kamenitza", "загорка": "zagorka",
        "ариана": "ariana", "шуменско": "shumensko", "пиринско": "pirinsko",
        "старопрамен": "staropramen", "девин": "devin", "велинград": "velingrad",
        "горна баня": "gorna banya", "бейк ролс": "bake rolls",
        "севън дейс": "7 days", "барни": "barni", "тук": "tuc",
        "милка": "milka", "орео": "oreo", "сникърс": "snickers",
        "марс": "mars", "туикс": "twix", "баунти": "bounty",
        "кит кат": "kit kat", "нескафе": "nescafe", "якобс": "jacobs",
        "липтон": "lipton", "нести": "nestea", "ббб": "bbb",
        "хелл": "hell", "хел": "hell", "ксиксо": "xixo", "хихо": "xixo",
        "айс кофи": "ice coffee", "монстър": "monster", "фюзтий": "fuzetea",
        "чизи": "chizi", "юлкер": "ulker",
        "ета": "ети", "линцер": "линцер жилиани", "лото": "lotto",
        "към.": "шоколад ", "ш-д": "шоколад", "б-ти": "бисквити",
        "б-ки": "бисквити", "кр-н": "кроасан", "ваф.": "вафла",
        "мин.вода": "минерална вода", "мин. вода": "минерална вода",
        "трап.вода": "трапезна вода", "трап. вода": "трапезна вода",
        "1.0": "1л", "1.25": "1.25л", "1.5": "1.5л", "2.0": "2л", "0.7": "700мл", "0.75": "750мл",
        "0.5": "500мл", "0.33": "330мл", "0.25": "250мл",
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    s = re.sub(r'\b(pet|x\d+|промо|promo|кен|can|бут|бутилка|стек)\b', ' ', s)
    s = re.sub(r'(\d+(?:\.\d+)?)\s*(мл|ml|л|l|гр|г|g|кг|kg|бр)', r'\1\2', s)
    s = re.sub(r'[^а-яa-z0-9\s\.]', ' ', s)
    return " ".join(s.split())

def check_rules_and_barcode(doc_name, barcode, df_nomen, custom_rules):
    name_norm = normalize_text(doc_name)
    raw_lower = str(doc_name).lower().strip()
    barcode_clean = re.sub(r'\D', '', str(barcode or ''))

    for line in custom_rules.splitlines():
        line_clean = line.strip()
        if not line_clean:
            continue
        nums = re.findall(r'(?:арт\.?\s*(?:no|№|#)?\s*|->\s*)(\d+)', line_clean, flags=re.IGNORECASE)
        if not nums:
            nums = re.findall(r'\b(\d{1,5})\b', line_clean)
        if not nums:
            continue
        art = float(nums[-1])

        m_arrow = re.search(r'^-?\s*(.+?)\s*->', line_clean)
        if m_arrow:
            kw_raw = m_arrow.group(1).lower().strip()
            kw_norm = normalize_text(kw_raw)
            if (kw_raw and kw_raw in raw_lower) or (kw_norm and kw_norm in name_norm):
                return art, f"[Правило] Арт No {int(art)}"
        else:
            rule_part = re.sub(r'(?:влиза|остави|под|арт|no|№|\d+).*$', '', line_clean, flags=re.IGNORECASE)
            rule_tokens = [t for t in normalize_text(rule_part).split() if len(t) >= 3]
            if len(rule_tokens) >= 2 and all(t in name_norm for t in rule_tokens):
                return art, f"[Правило] Арт No {int(art)}"

    if ("бианчи" in name_norm or "bianchi" in name_norm) and ("1кг" in name_norm or "1kg" in name_norm or "1.0" in raw_lower):
        return 1.0, "[Правило] Кафе Бианчи 1кг (Арт No 1)"
    if ("мляко" in name_norm or "milk" in name_norm) and ("1л" in name_norm or "1l" in name_norm or "1.0" in raw_lower) and "50мл" not in name_norm:
        return 4.0, "[Правило] Мляко 1л -> 20x50мл (Арт No 4)"
    if "шато карнобат" in name_norm and ("3л" in name_norm or "3 l" in name_norm):
        return 10.0, "[Правило] Шато Карнобат 3л (Арт No 10)"
    if "сайкъл" in name_norm and ("750" in name_norm or "0.75" in name_norm):
        return 18.0, "[Правило] Вино Сайкъл 750мл (Арт No 18)"

    if len(barcode_clean) >= 6 and '_bc' in df_nomen.columns:
        bc_matches = df_nomen[df_nomen['_bc'] == barcode_clean]
        if not bc_matches.empty:
            row = bc_matches.iloc[0]
            return float(row['_art']), f"[Баркод] {row['Име на артикул']}"
    return None, None

def apply_unit_conversions(art_no, doc_name, qty, price_no_vat):
    if art_no is None:
        return qty, price_no_vat
    art_int = int(float(art_no))
    name_norm = normalize_text(doc_name)
    if art_int == 1 and ("1кг" in name_norm or "1kg" in name_norm or qty <= 20):
        if "1кг" in name_norm or "1kg" in name_norm or "кафе" in name_norm:
            return round(qty * 140, 4), round(price_no_vat / 140.0, 4)
    if art_int == 4 and ("1л" in name_norm or "1l" in name_norm or "мляко" in name_norm):
        if "50мл" not in name_norm and "50ml" not in name_norm:
            return round(qty * 20, 4), round(price_no_vat / 20.0, 4)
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

def generate_with_fallback(client, contents_list, schema, models_to_try=None):
    if models_to_try is None:
        models_to_try = ["gemini-3-flash-preview", "gemini-3.1-flash-lite"]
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
                if any(k in err_str.lower() for k in ["503", "504", "429", "deadline", "timeout", "overloaded", "demand", "unavailable"]):
                    time.sleep(2)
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
        if ok_gh:
            st.success(msg_gh)
        else:
            st.warning(msg_gh)
    if "gh_status" in st.session_state:
        ok_gh, msg_gh = st.session_state.pop("gh_status")
        if ok_gh:
            st.success(msg_gh)
        else:
            st.warning(msg_gh)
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
        full_catalog_text = "\n".join([f"{int(r['_art'])}: {str(r['Име на артикул']).strip()}" for _, r in df_clean.iterrows()])
        client = genai.Client(api_key=api_key, http_options=types.HttpOptions(api_version="v1alpha"))

        total_files = len(uploaded_images)
        progress_bar = st.progress(0, text="Започва обработката на документите...")

        for file_idx, img_file in enumerate(uploaded_images):
            progress_bar.progress(file_idx / total_files, text=f"Обработка на документ {file_idx + 1} от {total_files}: {img_file.name}...")
            with st.spinner(f"Обработка на {img_file.name} ({file_idx + 1}/{total_files})..."):
                content_item = prepare_file(img_file)
                prompt = (
                    "Extract ALL numbered product rows from this Bulgarian invoice or receipt in exact order from row 1 to the very last row before the total sum. "
                    "CRITICAL RULES: "
                    "1) COMPLETENESS & ROW ORDER: Read every single numbered line item on the invoice sequentially (invoice_row_no = 1, 2, 3...) until the very last item before the final sum. NEVER stop early, NEVER merge or skip similar items (even if two consecutive rows have similar names or the same price, or start with 'ПОД.' / '#ПОД.'). Do NOT duplicate any row! "
                    "2) ROW ALIGNMENT & MATH VERIFICATION: Carefully align each product's exact quantity and line total (net_line_total from column 'Стойност'/'Сума') on the SAME horizontal row! Verify that quantity * unit_price_no_vat equals net_line_total. "
                    "3) PACKS & CARTONS (VERY IMPORTANT — CHECK BOTH CASES CAREFULLY!): "
                    "   - CASE A (Billed by CARTON/PACK, e.g. 'К-во: 1' or '3' cartons, while name says '/X 6/', '/X 12/', '/X 24/', '/X 50/'): Look at 'Ед. цена' and 'Стойност'! For example: 'ВОДКА ФЛИРТ 0.5л /X 6/', К-во = 3, Ед. цена = 19.48, Сума = 58.45 -> here 3 cartons * 6 = 18 bottles total, and unit_price_no_vat for 1 bottle = 19.48 / 6 = 3.247! Similarly, 'ВОДКА ЖИТНА 0.7 /X 6/', К-во = 3, Ед. цена = 27.15, Сума = 81.45 -> 3 * 6 = 18 bottles, unit_price_no_vat = 27.15 / 6 = 4.525! "
                    "   - CASE B (Billed by SINGLE PIECE even though '/X 6/' or '/X 24/' is in the product name!): Look at 'К-во', 'Ед. цена' and 'Стойност'! For example: 'ЛОТО ПИЦА 75 ГР. /X 24/ БФ', К-во = 10, Ед. цена = 0.675, Сума = 6.75 -> here К-во is ALREADY 10 single pieces (NOT 10 cartons of 24!), because 10 * 0.675 = 6.75! Set pieces_per_pack = 1 and raw_qty = 10! "
                    "   - RULE OF THUMB: Always check 'Стойност / К-во'! If 'Стойност / К-во' equals 'Ед. цена' AND 'Ед. цена' is for 1 piece (like 0.675 for a snack or 0.775 for 1 beer), then К-во is ALREADY in single pieces -> set pieces_per_pack = 1! Only multiply raw_qty by pack size (6, 12, 24) when 'Ед. цена' is the price of the ENTIRE carton/pack (e.g. 19.48 for 6 vodkas, 27.15 for 6 vodkas, 18.81 for 12 whiskies)! "
                    "4) 100% DISCOUNTS & BONUS LINES: "
                    "   - If a line has 'Арт. отст % = 100.00' or 'Сума = 0.000' or '0.00', set unit_price_no_vat = 0.0 and net_line_total = 0.0! "
                    "   - If an item row is followed immediately by a discount sub-row like '100% Търг. Отстъпка -11.50' equal to the item's value, set unit_price_no_vat = 0.0 for that item and do NOT output the discount sub-row as a separate product! "
                    "5) VAT: All prices in these invoices are WITHOUT VAT, so NEVER divide by 1.20. "
                    "6) SUPPLIER: Always extract supplier_name and supplier_eik of the SELLER/ISSUER company from the top header (NEVER the buyer 'СТЕО 17' / EIK '205840843')."
                )
                try:
                    response, used_model = generate_with_fallback(client, [content_item, prompt], InvoiceData, models_to_try=["gemini-3-flash-preview", "gemini-3.1-flash-lite"])
                    data = json.loads(response.text)
                    rows_data = data.get('rows', [])
                    unmatched_for_ai = []
                    resolved = {}

                    for i, r in enumerate(rows_data):
                        art_no, info_str = check_rules_and_barcode(r.get('doc_name', ''), r.get('barcode', ''), df_clean, custom_rules)
                        if art_no is not None:
                            resolved[i] = (art_no, info_str)
                        else:
                            cleaned_nm = clean_supplier_code_and_pack(r.get('doc_name', ''))
                            unmatched_for_ai.append(f"Row {i}: '{cleaned_nm}' (raw: '{r.get('doc_name', '')}')")

                    if unmatched_for_ai:
                        rules_hint = f"\nUser custom rules:\n{custom_rules}\n" if custom_rules.strip() else ""
                        match_prompt = (
                            "You are an expert Bulgarian retail store catalog matcher. Match each invoice item below to the single best matching Art No from the FULL PRODUCT CATALOG provided below.\n"
                            "IMPORTANT MATCHING RULES:\n"
                            "1. Understand Cyrillic/Latin transliterations and Bulgarian retail abbreviations: 'ХЕЛЛ'/'ХЕЛ' = 'Хел'/'Hell', 'КСИКСО' = 'Хихо'/'XIXO', 'АЙС КОФИ' = 'Хел Кафе'/'Ice Coffee', 'МОНСТЪР' = 'Monster', 'ФЮЗТИЙ' = 'Fuzetea', 'ЧИЗИ' = 'Чизи'/'Chizi', 'ЮЛКЕР' = 'Ulker', 'ПЕПСИ' = 'Pepsi', 'МИРИНДА' = 'Mirinda', 'БЕЙК РОЛС' = 'Bake Rolls', 'СЕВЪН ДЕЙС' = '7 Days', 'БАРНИ' = 'Barni', 'ТУК' = 'TUC', 'МИЛКА' = 'Milka', 'ОРЕО' = 'Oreo', 'ЛОТО' = 'Lotto', 'ЕТА' = 'Ети', 'ЛИНЦЕР ТЕЧ.ШОКОЛАД 50гр' = 'Линцер Жилиани 50гр', 'БББ' = 'БББ'/'BBB', 'КЪМ.'/'Ш-Д' = 'Шоколад', 'Б-ТИ'/'Б-КИ' = 'Бисквити', 'МИН.ВОДА' = 'Минерална вода', 'ТРАП.ВОДА' = 'Трапезна вода'.\n"
                            "2. EXACT VOLUME & WEIGHT MATCHING (CRITICAL): Always match the exact volume/weight! Never match 250ml to 500ml, never match 0.5л (500ml) to 200ml or 700ml (e.g. 'ВОДКА ФЛИРТ 0.5л' MUST match 500ml/0.5л plain vodka, NEVER 200ml flavored apple vodka or 700ml!).\n"
                            "3. CATEGORY & FLAVOR SAFETY (CRITICAL): NEVER match salted biscuits/crackers (like 'ЧИЗИ СОЛЕНИ БИСКВИТИ') to chocolate! NEVER match plain unflavored vodka ('ВОДКА ФЛИРТ 0.5л') to flavored vodka ('зелена ябълка', 'праскова')! NEVER match food/snacks to newspapers/magazines/tobacco.\n"
                            "4. Specific known store mappings: 'Б-С ЧЕРНОМОРЕЦ 120гр' -> 'Бисквити Черноморец 120гр', 'ВА Б.ЕМИ МЛЕЧЕН КРЕМ 180гр' -> 'Еми Млечен Крем 200гр', 'ВА Б.ЛОКУМКИ 150гр' -> 'Суит + Локумки 150гр', 'ГРИЗИНИ ЛИМЕЦ/САЛЦА МАК 220гр' -> 'Гризини Салца Стикс 250гр'.\n"
                            "5. If no product in the catalog reasonably matches the item, return empty string ''.\n"
                            f"{rules_hint}\n"
                            "ITEMS TO MATCH:\n" + "\n".join(unmatched_for_ai) + "\n\n"
                            "FULL PRODUCT CATALOG (Art No: Product Name):\n" + full_catalog_text
                        )
                        try:
                            m_resp, _ = generate_with_fallback(client, [match_prompt], CandidateMatchList, models_to_try=["gemini-3.1-flash-lite"])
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
                        ppp = max(1, int(r.get('pieces_per_pack', 1)))
                        price_no_vat = float(r.get('unit_price_no_vat', 0.0))
                        line_tot = float(r.get('net_line_total', 0.0))
                        doc_nm = r.get('doc_name', '')

                        pack_mult = extract_pack_multiplier(doc_nm)
                        if line_tot > 0 and price_no_vat > 0 and raw_q > 0:
                            if ppp == 1 and pack_mult > 1:
                                ratio_carton = line_tot / (raw_q * price_no_vat)
                                if 0.96 <= ratio_carton <= 1.04 and price_no_vat > 5.0:
                                    ppp = pack_mult
                                    price_no_vat = price_no_vat / float(pack_mult)
                            calc_tot = raw_q * ppp * price_no_vat
                            if abs(calc_tot - line_tot) / max(line_tot, 0.01) > 0.06:
                                inferred_total_pcs = round(line_tot / price_no_vat)
                                if inferred_total_pcs >= 1 and abs(inferred_total_pcs * price_no_vat - line_tot) / max(line_tot, 0.01) <= 0.04:
                                    raw_q = float(inferred_total_pcs)
                                    ppp = 1

                        qty = raw_q * ppp
                        price_no_vat = round(price_no_vat, 4)
                        art_no, match_info = resolved.get(i, (None, "Не е намерен в номенклатурата"))
                        qty, price_no_vat = apply_unit_conversions(art_no, doc_nm, qty, price_no_vat)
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
                            "_Проверка (Фактура -> Номенклатура)": doc_nm,
                            "_raw_doc_name": doc_nm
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
        progress_bar.progress(1.0, text="Всички документи са обработени!")

total_docs = len(st.session_state["processed_docs"])
edited_dfs = {}

for idx, doc in enumerate(st.session_state["processed_docs"]):
    st.subheader(f"Документ {idx + 1}/{total_docs}: Фактура No {doc['doc_number']} ({doc['file_name']})")
    st.info(f"Разчетен доставчик: '{doc.get('supplier_name', '')}' | ЕИК: '{doc.get('supplier_eik', '')}' | Валута: {doc['currency']} | Модел: {doc['used_model']}")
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
                        cur_qty = float(doc["df"].at[r_i, "Kоличество"])
                        cur_price = float(doc["df"].at[r_i, "Доставна цена без ДДС"])
                        new_qty, new_price = apply_unit_conversions(chosen_art, raw_doc, cur_qty, cur_price)
                        doc["df"].at[r_i, "Артикулен номер"] = chosen_art
                        doc["df"].at[r_i, "Артикул"] = chosen_name
                        doc["df"].at[r_i, "Kоличество"] = new_qty
                        doc["df"].at[r_i, "Доставна цена без ДДС"] = new_price
                        doc["df"].at[r_i, "Доставна цена с ДДС"] = round(new_price * 1.20, 4)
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
        "_raw_doc_name", "Баркод", "Валута", "Данъчна група", "Мерна ед.",
        "Референтен номер на операцията", "Партида", "Най-добър до (само за доставка)"
    ]
    display_df = doc["df"].drop(columns=hide_cols, errors="ignore").copy()
    table_height = max(140, (len(display_df) + 1) * 36 + 12)
    edited_df = st.data_editor(
        display_df,
        height=table_height,
        hide_index=True,
        disabled=["№"],
        num_rows="dynamic",
        key=f"ed_{idx}_{doc['file_name']}",
        use_container_width=True
    )
    edited_dfs[idx] = edited_df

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

            if st.button(f"Запиши като ЧЕРНОВА в I-CASH", key=f"send_{idx}"):
                ok, res = st.session_state["icash_client"].create_draft_delivery(store_id=store_id, cash_register_id=reg_id, contragent_id=sup_id, doc_number=doc["doc_number"], doc_date=doc.get("doc_date", ""), rows=edited_df.to_dict(orient="records"))
                if ok:
                    st.success(f"Създадена е чернова на доставка No {res['OperationID']} в I-CASH! Добавени редове: {res['added_count']}.")
                    if res["skipped"]:
                        st.warning("Пропуснати редове (без Арт No): " + ", ".join(res["skipped"]))
                else:
                    st.error(res)
    st.divider()

if total_docs >= 2 and "icash_client" in st.session_state:
    st.subheader(f"Масово записване в I-CASH ({total_docs} документа)")
    if st.button(f"Запиши ВСИЧКИ {total_docs} фактури като отделни ЧЕРНОВИ в I-CASH", type="primary", use_container_width=True, key="send_all_icash"):
        for idx, doc in enumerate(st.session_state["processed_docs"]):
            s_id = st.session_state.get(f"st_{idx}")
            r_id = st.session_state.get(f"rg_{idx}")
            sup_id = st.session_state.get(f"sp_{idx}")
            cur_rows = edited_dfs[idx].to_dict(orient="records")
            ok, res = st.session_state["icash_client"].create_draft_delivery(
                store_id=s_id,
                cash_register_id=r_id,
                contragent_id=sup_id,
                doc_number=doc["doc_number"],
                doc_date=doc.get("doc_date", ""),
                rows=cur_rows
            )
            if ok:
                st.success(f"Документ {idx + 1} (Фактура {doc['doc_number']}): Създадена е чернова No {res['OperationID']} (редове: {res['added_count']}).")
                if res["skipped"]:
                    st.warning(f"Фактура {doc['doc_number']} - пропуснати редове (без Арт No): " + ", ".join(res["skipped"]))
            else:
                st.error(f"Документ {idx + 1} (Фактура {doc['doc_number']}): {res}")
