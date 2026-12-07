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
    invoice_row_no: int = Field(default=0, description="Printed line number from column 'N:' or '№' on the invoice (1, 2, 3...). Read EVERY numbered row sequentially without skipping any.")
    doc_name: str = Field(description="Exact product name from the invoice")
    barcode: str = Field(default="", description="Barcode/EAN if printed on invoice, otherwise empty")
    raw_qty: float = Field(description="Quantity printed in the Quantity ('Кол.' / 'К-во') column on this exact row")
    pieces_per_pack: int = Field(default=1, description="Pieces per pack/box ONLY if the Quantity column is in boxes/packs (e.g. '1' box) AND the unit price printed is for the whole box (e.g. /X 12/, /X 6/). If the unit price is ALREADY for 1 single bottle/piece (like beer cans or soft drinks where qty is already 12 or 24), return 1.")
    unit_price_no_vat: float = Field(description="Final unit price WITHOUT VAT for 1 SINGLE PIECE/BOTTLE after all discounts. CRITICAL: If billed by box/pack (pieces_per_pack > 1) and the invoice prints the box price, divide the box price by pieces_per_pack so this field is ALWAYS the price of 1 single piece! If discount is 100% or line total is 0.00, return 0.0. NEVER divide by 1.20.")
    net_line_total: float = Field(default=0.0, description="Final net line total WITHOUT VAT printed in the rightmost 'Стойност' / 'Сума' column for this row (after any trade discounts). Return 0.0 if free/bonus or 100% discount.")

class InvoiceData(BaseModel):
    supplier_eik: str = Field(default="", description="9-digit EIK / Bulstat of the supplier (ЕИК на доставчика), NOT the buyer 205840843")
    doc_number: str = Field(description="Invoice or delivery note number")
    supplier_name: str = Field(default="", description="Supplier / issuer company name from the invoice (Доставчик / Изпълнител), NEVER the buyer СТЕО 17")
    currency: str = Field(default="EUR", description="Currency: 'EUR' or 'BGN'")
    rows: list[InvoiceRow]
    doc_date: str = Field(default="", description="Invoice date in YYYY-MM-DD format (e.g. 2026-12-04)")

class CandidateChoice(BaseModel):
    row_index: int
    chosen_art_no: str = Field(description="Exact Art No from candidates/catalog or empty string if none matches")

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
    image.save(buf, format="JPEG", quality=88, optimize=True)
    return types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")

def clean_supplier_code(s):
    s = str(s).strip()
    s = re.sub(r'^\d{5,7}\s+', '', s)
    s = re.sub(r'\s*/\s*(?:[xXхХ]\s*)?\d+\s*(?:БР\.?|Ш\.?Б\\.?|К-Т|БОКС|ВП|КТ)?\s*/?\s*$', '', s, flags=re.IGNORECASE)
    return s.strip()

def normalize_text(s):
    s = clean_supplier_code(s).lower()
    s = s.replace(",", ".")
    s = re.sub(r'\bва\s+б\.', 'бисквити ', s)
    s = re.sub(r'\bва\b', 'вафли', s)
    s = re.sub(r'\bв-ла\b', 'вафла', s)
    s = re.sub(r'\bв\.ная\b', 'вафла ная', s)
    s = re.sub(r'\bпр\b', 'престиж', s)
    s = re.sub(r'\bго\b', 'голдън', s)
    s = re.sub(r'\bб-с\b', 'бонбони бисквити', s)
    s = re.sub(r'\bтеч\.\s*шоколад\b', 'течен шоколад', s)
    s = re.sub(r'\bмин\.\s*вода\b', 'минерална вода', s)
    s = re.sub(r'\bтрап\.\s*вода\b', 'трапезна вода', s)
    s = re.sub(r'\bен\.\s*нап\.?\b', 'енергийна напитка', s)
    s = re.sub(r'\bш-д\b', 'шоколад', s)
    s = re.sub(r'\bкъм\.\b', 'шоколад', s)
    s = re.sub(r'\bб-ти\b', 'бисквити', s)
    s = re.sub(r'\bб-ки\b', 'бисквити', s)
    s = re.sub(r'\bкр-н\b', 'кроасан', s)
    s = re.sub(r'\bваф\.\b', 'вафла', s)

    replacements = {
        "хелл": "хел hell", "хел": "хел hell", "hell": "хел hell",
        "ксиксо": "хихо xixo", "хихо": "хихо xixo", "xixo": "хихо xixo",
        "айс кофи": "хел кафе ice coffee", "ice coffee": "хел кафе ice coffee",
        "монстър": "monster монстър", "monster": "monster монстър",
        "фюзтий": "fuzetea фюзтий", "фюз тий": "fuzetea фюзтий", "fuzetea": "fuzetea фюзтий",
        "капи": "cappy капи", "джой": "joy джой", "зиро": "zero зиро",
        "фанта": "fanta фанта", "спрайт": "sprite спрайт",
        "кока кола": "coca cola кока кола", "кока-кола": "coca cola кока кола",
        "швепс": "schweppes швепс", "банка": "банкя", "банкя": "банкя bankya",
        "роса": "rosa роса", "девин": "devin девин", "велинград": "velingrad велинград",
        "горна баня": "gorna banya горна баня", "пирин": "пирин минерална вода pirin",
        "пепси": "pepsi пепси", "миринда": "mirinda миринда",
        "бейк ролс": "bake rolls бейк ролс", "севън дейс": "7 days севън дейс", "7дейс": "7 days севън дейс",
        "барни": "barni барни", "тук": "tuc тук", "милка": "milka милка", "орео": "oreo орео",
        "сникърс": "snickers сникърс", "марс": "mars марс", "туикс": "twix туикс",
        "баунти": "bounty баунти", "кит кат": "kitkat кит кат", "киткат": "kitkat кит кат",
        "нескафе": "nescafe нескафе", "якобс": "jacobs якобс",
        "липтон": "lipton липтон", "нести": "nestea нести",
        "ариана": "ariana ариана", "загорка": "zagorka загорка",
        "шуменско": "shumensko шуменско", "пиринско": "pirinsko пиринско",
        "старопрамен": "staropramen старопрамен", "хайнекен": "heineken хайнекен",
        "хейнекен": "heineken хайнекен", "будвайзер": "budweiser будвайзер",
        "карлсберг": "carlsberg карлсберг", "редбул": "red bull редбул", "ред бул": "red bull редбул",
        "лото": "lotto лото", "ета": "ети eta",
        "0.75": "750мл", "0.7": "700мл", "0.500": "500мл", "0.5": "500мл", "0.4": "400мл",
        "0.330": "330мл", "0.33": "330мл", "0.250": "250мл", "0.25": "250мл", "0.2": "200мл",
        "1.0": "1л", "1.20": "1.2л", "1.2": "1.2л", "1.25": "1.25л", "1.5": "1.5л", "2.0": "2л", "3.0": "3л",
    }
    for k, v in replacements.items():
        s = re.sub(r'(?<![а-яa-z0-9])' + re.escape(k) + r'(?![а-яa-z0-9])', v, s)

    s = re.sub(r'\b(pet|pvc|x\d+|промо|promo|кен|can|бут|бутилка|стек|бокс|кт|вп|бф|чувал|жълт|червен|розов|сан|bg)\b', ' ', s)
    s = re.sub(r'(\d+(?:\.\d+)?)\s*(мл|ml|л|l|гр|г|g|кг|kg|бр)', r'\1\2', s)
    s = re.sub(r'[^а-яa-z0-9\s\.]', ' ', s)
    return " ".join(s.split())

def check_rules_and_barcode(doc_name, barcode, df_nomen, custom_rules):
    name_norm = normalize_text(doc_name)
    raw_lower = str(doc_name).lower().strip()
    clean_lower = clean_supplier_code(doc_name).lower().strip()
    barcode_clean = re.sub(r'\D', '', str(barcode or ''))
    art_set = set(df_nomen['_art'].tolist())

    for line in custom_rules.splitlines():
        line_s = line.strip()
        if not line_s:
            continue
        m_art = re.search(r'(?:арт\.?\s*(?:no|№|номер)?\s*[:\-]?\s*|->\s*)(\d+)\s*$', line_s, re.IGNORECASE)
        if not m_art:
            m_art = re.search(r'(\d+)\s*\.?\s*$', line_s)
        if m_art:
            art_val = float(m_art.group(1))
            if art_val not in art_set:
                continue
            kw_part = line_s[:m_art.start()].strip()
            kw_part = re.sub(r'^[\-\*•]+\s*', '', kw_part)
            kw_part = re.sub(r'(?:влиза(?:т)?\s+под|остави|->|=>|=)\s*$', '', kw_part, flags=re.IGNORECASE).strip()
            if len(kw_part) >= 3:
                kw_raw = kw_part.lower()
                kw_clean = clean_supplier_code(kw_part).lower()
                kw_norm = normalize_text(kw_part)
                if (kw_raw in raw_lower) or (kw_clean and kw_clean in clean_lower) or (kw_norm and len(kw_norm) >= 4 and kw_norm in name_norm):
                    return art_val, f"[Правило] Арт No {int(art_val)}"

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

def save_rules_to_github(new_rules_text):
    token = st.secrets.get("GITHUB_TOKEN", "") if hasattr(st, "secrets") else ""
    repo = st.secrets.get("GITHUB_REPO", "sa9026mm/fakturi-import") if hasattr(st, "secrets") else "sa9026mm/fakturi-import"
    if not token:
        return False, "Липсва GITHUB_TOKEN в Secrets"
    api_url = f"https://api.github.com/repos/{repo}/contents/rules.txt"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "FakturiApp"
    }
    sha = None
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            info = json.loads(resp.read().decode("utf-8"))
            sha = info.get("sha")
    except Exception:
        sha = None

    payload = {
        "message": "Auto-update rules.txt from FakturiApp",
        "content": base64.b64encode(new_rules_text.encode("utf-8")).decode("ascii")
    }
    if sha:
        payload["sha"] = sha

    try:
        req_put = urllib.request.Request(
            api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json"},
            method="PUT"
        )
        with urllib.request.urlopen(req_put, timeout=15) as resp:
            if resp.status in (200, 201):
                return True, "Запазено завинаги в GitHub!"
            return False, f"GitHub статус: {resp.status}"
    except Exception as e:
        return False, f"Грешка при запис в GitHub: {e}"

def find_best_supplier(extracted_name, extracted_eik, suppliers_list):
    if not suppliers_list:
        return None
    eik_clean = re.sub(r'\D', '', str(extracted_eik or ''))
    if eik_clean == "205840843":
        eik_clean = ""
    if extracted_name and "стео" in str(extracted_name).lower():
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

def make_genai_client(api_key_str, api_ver=None):
    key_clean = str(api_key_str).strip()
    opts = {}
    if api_ver:
        opts["api_version"] = api_ver
    if not key_clean.startswith("AIza"):
        opts["headers"] = {"x-goog-api-key": key_clean}
    if opts:
        return genai.Client(api_key=key_clean, http_options=types.HttpOptions(**opts))
    return genai.Client(api_key=key_clean)

def generate_with_fallback(api_key_str, contents_list, schema, prefer_accurate=False):
    if prefer_accurate:
        plan = [
            ("gemini-3-flash-preview", 1, 90),
            ("gemini-3.1-flash-lite", 2, 75),
        ]
    else:
        plan = [
            ("gemini-3.1-flash-lite", 2, 75),
            ("gemini-3-flash-preview", 1, 90),
        ]
    last_error = None
    for model_name, max_attempts, timeout_sec in plan:
        for attempt in range(max_attempts):
            try:
                client = make_genai_client(api_key_str)
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents_list,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=0.0,
                        http_options=types.HttpOptions(timeout=timeout_sec * 1000),
                    ),
                )
                return response, model_name
            except Exception as e:
                last_error = e
                err_str = str(e)
                if "ACCESS_TOKEN_TYPE_UNSUPPORTED" in err_str or "API key not valid" in err_str:
                    for ver in ("v1alpha", "v1beta"):
                        try:
                            client_v = make_genai_client(api_key_str, api_ver=ver)
                            response = client_v.models.generate_content(
                                model=model_name,
                                contents=contents_list,
                                config=types.GenerateContentConfig(
                                    response_mime_type="application/json",
                                    response_schema=schema,
                                    temperature=0.0,
                                ),
                            )
                            return response, model_name
                        except Exception as e2:
                            last_error = e2
                if "503" in err_str or "429" in err_str or "504" in err_str or "deadline" in err_str.lower() or "overloaded" in err_str.lower() or "demand" in err_str.lower() or "timeout" in err_str.lower():
                    time.sleep(3)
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
        st.session_state["gh_status"] = (ok_gh, msg_gh)
    if "gh_status" in st.session_state:
        ok_gh, msg_gh = st.session_state["gh_status"]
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

uploaded_images = st.file_uploader("Качете снимки или PDF на фактури", type=["jpg", "jpeg", "png", "webp", "pdf"], accept_multiple_files=True)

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
                    "Extract ALL numbered product rows sequentially from this Bulgarian invoice or receipt (every single line from row 1 to the very last line before the total). CRITICAL RULES:\n"
                    "1) COMPLETENESS & ROW ORDER: Look at the line number column ('N:' or '№' on the left: 1, 2, 3, 4, 5, 6, 7...). You MUST extract EVERY single numbered row without skipping or merging similar rows (e.g., if row 5 is 'ЛОАКЕР Тортина бяла', row 6 is 'ЛОАКЕР Тортина оригинал', and row 7 is 'ЛОАКЕР Тортина тъмен шоколад', ALL THREE must be extracted separately in exact order!). Also extract all gift/bonus lines at the bottom (e.g. '#ПОД.', '0.00').\n"
                    "2) ROW ALIGNMENT & MATH CHECK (net_line_total): Invoices often have intermediate columns between Product Name and Quantity (such as 'Партида', 'Срок на годност', 'Баркод', 'МЕ'). Trace each row horizontally from left to right and ALSO read the rightmost net line total ('Стойност' / 'Сума' WITHOUT VAT) into net_line_total! Verify on every row that: raw_qty * unit_price_no_vat ≈ net_line_total (or box price if billed by box). NEVER shift quantities from an adjacent row!\n"
                    "3) 100% DISCOUNTS & SEPARATE DISCOUNT LINES: If a row has 'Арт. отст % = 100.00' or 'Сума = 0.000', OR if immediately below a product row there is a separate discount row like '100% Търг. Отстъпка -11.50' equal to the product's value, set unit_price_no_vat = 0.0 and net_line_total = 0.0 for that product row and DO NOT create a separate product row for the discount line! If there is a partial discount line below a product, subtract it from that product's net_line_total.\n"
                    "4) PACKS / BOXES (/X 12/, /X 6/, /12 БР./, /X 24/, /X 25/, 'БОКС', 'СТЕК'):\n"
                    "   - Case A (Billed by BOX, e.g., Spirits/Alcohol, Boxed Wine, Zayo Bayo, Tissues, Coca-Cola HBC stacks): Quantity printed is small (e.g. 1, 2, 5 boxes) AND the unit price printed is for the WHOLE BOX. Set pieces_per_pack = pack count (e.g. 12, 6, 24) AND divide the box price by pieces_per_pack so unit_price_no_vat is the price for 1 SINGLE BOTTLE/PIECE!\n"
                    "   - Case B (Billed by SINGLE PIECE, e.g., Beer cans, Red Bull, Soft drinks where qty is already 12, 24, 48): Quantity printed is ALREADY in single cans/bottles AND the unit price printed is already for 1 can/bottle. Set pieces_per_pack = 1 and do NOT divide the price!\n"
                    "5) All prices on these invoices are WITHOUT VAT, so NEVER divide by 1.20. NEVER use retail banderol prices on cigarettes.\n"
                    "6) Return doc_number, doc_date (YYYY-MM-DD), supplier_name (seller/issuer company name, NEVER buyer 'СТЕО 17 ЕООД'), supplier_eik (9-digit EIK of seller, NEVER '205840843'), and rows."
                )
                try:
                    response, used_model = generate_with_fallback(api_key, [content_item, prompt], InvoiceData, prefer_accurate=True)
                    data = json.loads(response.text)
                    rows_data = data.get('rows', [])
                    unmatched_for_ai = []
                    resolved = {}

                    for i, r in enumerate(rows_data):
                        art_no, info_str = check_rules_and_barcode(r.get('doc_name', ''), r.get('barcode', ''), df_clean, custom_rules)
                        if art_no is not None:
                            resolved[i] = (art_no, info_str)
                        else:
                            cleaned_doc = clean_supplier_code(r.get('doc_name', ''))
                            unmatched_for_ai.append(f"Row {i}: raw='{r.get('doc_name', '')}' | clean='{cleaned_doc}'")

                    if unmatched_for_ai:
                        match_prompt = (
                            "You are matching Bulgarian invoice lines to a store's product catalog (ArtNo: ProductName).\n"
                            "CRITICAL MATCHING RULES:\n"
                            "1) TRANSLITERATION & BRANDS: Match Cyrillic and Latin equivalents accurately:\n"
                            "   - 'ХЕЛЛ' / 'ХЕЛ' = 'Хел' (e.g. 'ХЕЛЛ ЕНЕРГИЙНА НАПИТКА ... 250 МЛ.' -> 'Енергийна напитка Хел 250мл.' ArtNo 388, NEVER 500мл!).\n"
                            "   - 'КСИКСО СТУДЕН ЧАЙ ... 250 МЛ.' = 'Хихо 250мл.' (ArtNo 2346, XIXO in Cyrillic).\n"
                            "   - 'АЙС КОФИ ... 250 МЛ.' = 'Хел Кафе 250мл.' (ArtNo 1526).\n"
                            "   - 'МОНСТЪР' = 'Monster'; 'ФЮЗТИЙ' = 'Fuzetea'; 'ПИРИН 1.20 Л' = Pirin water 1.2L; 'ЛОТО' = 'Lotto'.\n"
                            "   - 'РАКИЯ БУРГАС 63 0.5л' (without 'Перлова') -> match regular 'Ракия Бургас 63 500мл', NOT 'Перлова' unless 'ПЕРЛОВА' is written on the invoice!\n"
                            "   - 'БЕЙК РОЛС' = 'Бейк Ролс' / 'Bake Rolls'; 'СЕВЪН ДЕЙС' = 'Севън Дейс'; 'ТУК' = 'Бисквити ТУК'; 'МИЛКА' = 'Милка'.\n"
                            "2) VOLUME / WEIGHT FIRST: Exact volume/weight (e.g. 250мл vs 500мл, 120гр vs 250гр, 50гр vs 100гр) is critical!\n"
                            "   - 'Б-С ЧЕРНОМОРЕЦ ПОРТ. 120гр' -> 'Бисквити Черноморец 120гр' (ArtNo 2526).\n"
                            "   - 'ВА Б.ЕМИ МЛЕЧЕН КРЕМ 180гр' -> 'Еми Млечен Крем 200гр' (ArtNo 484).\n"
                            "   - 'ВА Б.ЛОКУМКИ 150гр' -> 'Суит + Локумки 150гр' (ArtNo 3266).\n"
                            "   - 'ВА ГРИЗИНИ ЛИМЕЦ 220гр' / 'САЛЦА МАК 220гр' -> 'Гризини Салца Стикс 250гр' (ArtNo 669).\n"
                            "   - 'ГО В-ЛА ЧАЙКА 50гр' -> 'Вафла Чайка 60гр' (ArtNo 3512).\n"
                            "   - 'ЕТА СОЛЕТИ ПУКАЩИ' -> 'Солети Ети пукащи 50гр' (ArtNo 2406).\n"
                            "   - 'ЛИНЦЕР ТЕЧ.ШОКОЛАД 50гр' -> 'Линцер Жилиани 50гр' (ArtNo 583).\n"
                            "   - 'ПР В.НАЯ 8-ца 140гр' -> 'Вафли Ная 6 бр. 140гр' (ArtNo 1176).\n"
                            "3) CATEGORY SAFETY: NEVER match food/sweets/drinks to newspapers, magazines (e.g. СПИСАНИЕ), cigarettes, or non-food items.\n"
                            "4) Custom store rules (highest priority):\n" + custom_rules + "\n\n"
                            "FULL CATALOG (ArtNo: Name):\n" + full_catalog_text + "\n\n"
                            "INVOICE ITEMS TO MATCH:\n" + "\n".join(unmatched_for_ai) + "\n\n"
                            "Return the exact ArtNo for each row_index, or empty string if truly absent from catalog."
                        )
                        try:
                            m_resp, _ = generate_with_fallback(api_key, [match_prompt], CandidateMatchList, prefer_accurate=False)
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
                        pack_q = max(1.0, float(r.get('pieces_per_pack', 1)))
                        qty = raw_q * pack_q
                        price_no_vat = round(float(r.get('unit_price_no_vat', 0.0)), 4)
                        line_tot = float(r.get('net_line_total', 0.0))

                        # Self-healing math check: if net_line_total is present and qty * price disagrees, fix qty!
                        if line_tot > 0.01 and price_no_vat > 0.001:
                            expected_tot = qty * price_no_vat
                            if abs(expected_tot - line_tot) > max(0.05, 0.03 * line_tot):
                                implied_qty = line_tot / price_no_vat
                                if abs(implied_qty - round(implied_qty)) < 0.06 and round(implied_qty) >= 1:
                                    qty = float(round(implied_qty))

                        price_with_vat = round(price_no_vat * 1.20, 4)
                        art_no, match_info = resolved.get(i, (None, "Не е намерен в номенклатурата"))
                        nom_name = str(art_to_name.get(art_no, "")) if art_no is not None else ""
                        row_num_display = int(r.get('invoice_row_no', 0)) or (i + 1)
                        import_rows.append({
                            "№": row_num_display,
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

docs_list = st.session_state["processed_docs"]
edited_tables = {}
selected_suppliers = {}
selected_stores = {}
selected_registers = {}

for idx, doc in enumerate(docs_list):
    st.subheader(f"Документ {idx + 1}/{len(docs_list)}: Фактура No {doc['doc_number']} ({doc['file_name']})")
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
    display_df = doc["df"].drop(columns=hide_cols, errors="ignore")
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
    edited_tables[idx] = edited_df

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

            selected_stores[idx] = store_id
            selected_registers[idx] = reg_id
            selected_suppliers[idx] = sup_id

            if st.button(f"Запиши само тази фактура като ЧЕРНОВА в I-CASH", key=f"send_{idx}"):
                ok, res = st.session_state["icash_client"].create_draft_delivery(store_id=store_id, cash_register_id=reg_id, contragent_id=sup_id, doc_number=doc["doc_number"], doc_date=doc.get("doc_date", ""), rows=edited_df.to_dict(orient="records"))
                if ok:
                    st.success(f"Създадена е чернова на доставка No {res['OperationID']} в I-CASH! Добавени редове: {res['added_count']}.")
                    if res["skipped"]:
                        st.warning("Пропуснати редове (без Арт No): " + ", ".join(res["skipped"]))
                else:
                    st.error(res)
    st.divider()

if len(docs_list) >= 2 and "icash_client" in st.session_state:
    st.subheader(f"Масово записване в I-CASH ({len(docs_list)} документа)")
    if st.button(f"Запиши ВСИЧКИ {len(docs_list)} фактури като отделни ЧЕРНОВИ в I-CASH", type="primary", use_container_width=True):
        results_summary = []
        for idx, doc in enumerate(docs_list):
            ok, res = st.session_state["icash_client"].create_draft_delivery(
                store_id=selected_stores[idx],
                cash_register_id=selected_registers[idx],
                contragent_id=selected_suppliers[idx],
                doc_number=doc["doc_number"],
                doc_date=doc.get("doc_date", ""),
                rows=edited_tables[idx].to_dict(orient="records")
            )
            if ok:
                msg = f"Документ {idx + 1} (Фактура {doc['doc_number']}): Чернова No {res['OperationID']} ({res['added_count']} реда)"
                if res["skipped"]:
                    msg += f" | Пропуснати: {', '.join(res['skipped'])}"
                results_summary.append((True, msg))
            else:
                results_summary.append((False, f"Документ {idx + 1} (Фактура {doc['doc_number']}): {res}"))
        for is_ok, msg in results_summary:
            if is_ok:
                st.success(msg)
            else:
                st.error(msg)
