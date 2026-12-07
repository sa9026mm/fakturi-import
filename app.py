import streamlit as st
import pandas as pd
import io
import os
import re
import json
import time
import base64
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from PIL import Image
from pydantic import BaseModel, Field
from typing import List, Optional
from google import genai
from google.genai import types
import openpyxl
from icash_api import ICashClient

st.set_page_config(page_title="Автоматичен импорт на фактури -> I-CASH", layout="wide")

# --- КОНФИГУРАЦИЯ ---
SUPPLIER_EIK_MAP = {
    "200130750": "99",    # ДЕЛИВЪРИ БЪЛГАРИЯ ЕООД
    "175230521": "62",    # ВАЛДИ ЕООД
    "131032463": "24",    # КОКА КОЛА ХБК БЪЛГАРИЯ ЕАД
    "131012382": "25",    # ОРБИКО БЪЛГАРИЯ ЕООД
    "131365203": "7",     # МИХАЙЛОВИ ТРЕЙД ЕООД
    "131317315": "148",   # БУТИЛИРАЩА КОМПАНИЯ ГОРНА БАНЯ
    "200725068": "165",   # АВАЛОН МАРКЕТ ЕООД
    "202385980": "155",   # ЕФЕКТ 2002 ЕООД
    "131288169": "27",    # ИНКОФУДС ООД
    "115009184": "18",    # ВИСТА АВТ АД
    "204637425": "195",   # ЯСКО КОМЕРС
}

DEFAULT_RULES = """- Всички разфасовки 3л на Шато Карнобат влизат под Арт № 10.
- Всички сортове Вино Сайкъл 750мл влизат под Арт № 16.
- Трапезна вода Сердика липсва в номенклатурата -> остави Арт № празен.
"""

RULES_FILE = "rules.txt"
GITHUB_REPO = "sa9026mm/fakturi-import"
GITHUB_FILE_PATH = "rules.txt"

def load_rules():
    if os.path.exists(RULES_FILE):
        with open(RULES_FILE, "r", encoding="utf-8") as f:
            return f.read()
    return DEFAULT_RULES

def save_rules_to_github(rules_text):
    token = st.secrets.get("GITHUB_TOKEN", "") if "GITHUB_TOKEN" in st.secrets else os.environ.get("GITHUB_TOKEN", "")
    if not token:
        return False, "Липсва GITHUB_TOKEN в Secrets!"
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{GITHUB_FILE_PATH}"
    headers = {
        "Authorization": f"token {token.strip()}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "Streamlit-Fakturi-App"
    }
    sha = None
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            sha = data.get("sha")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return False, f"GitHub GET грешка: {e.code} {e.reason}"
    except Exception as e:
        return False, f"Мрежова грешка: {e}"

    payload = {
        "message": "Auto-update rules.txt from Streamlit app",
        "content": base64.b64encode(rules_text.encode("utf-8")).decode("utf-8"),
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
            return False, f"GitHub статус: {resp.status}"
    except Exception as e:
        return False, f"Грешка при запис в GitHub: {e}"

def save_rules(rules_text):
    with open(RULES_FILE, "w", encoding="utf-8") as f:
        f.write(rules_text)
    ok, msg = save_rules_to_github(rules_text)
    return ok, msg

# --- PYDANTIC МОДЕЛИ ---
class InvoiceRow(BaseModel):
    invoice_row_no: Optional[int] = Field(None, description="Пореден номер на реда от колона N / № на фактурата (1, 2, 3...)")
    product_name: str = Field(..., description="Точното наименование на стоката от фактурата")
    barcode: Optional[str] = Field(None, description="Баркод / EAN (ако е изписан на реда)")
    raw_qty: float = Field(..., description="Количеството, изписано в колона Количество на фактурата")
    pieces_per_pack: int = Field(1, description="Брой единични бройки в стек/кашон, АКО на фактурата се фактурира на кашон/стек и цената е за целия кашон. Ако количеството вече е в единични бройки, сложи 1.")
    unit_price_no_vat: float = Field(..., description="Единична цена БЕЗ ДДС за 1 ЕДИНИЧНА БРОЙКА. Ако има 100% отстъпка или сума 0.00, сложи 0.0.")
    net_line_total: Optional[float] = Field(None, description="Крайната стойност / сума на реда без ДДС (от колона Стойност / Сума)")
    is_bonus: bool = Field(False, description="True ако редът е подарък / бонус / 100% търговска отстъпка със стойност 0.00")

class InvoiceData(BaseModel):
    invoice_number: str = Field(..., description="Номер на фактурата (само цифри)")
    currency: str = Field("BGN", description="Валута на документа (BGN или EUR)")
    supplier_name: str = Field(..., description="Име на фирмата ДОСТАВЧИК (издател на фактурата, НИКОГА купувача СТЕО 17)")
    supplier_eik: str = Field(..., description="ЕИК / Булстат на ДОСТАВЧИКА (НИКОГА 205840843)")
    rows: List[InvoiceRow]

class MatchedItem(BaseModel):
    row_index: int
    matched_code: Optional[str] = Field(None, description="Кодът (Арт №) от номенклатурата или null, ако няма сигурно съвпадение")

class MatchResponse(BaseModel):
    matches: List[MatchedItem]

# --- ТРАНСЛИТЕРАЦИЯ И НОРМАЛИЗАЦИЯ ---
TRANSLIT_MAP = {
    "монстър": "monster", "фюзтий": "fuzetea", "фюз тий": "fuzetea",
    "пепси": "pepsi", "миринда": "mirinda", "хайнекен": "heineken",
    "каменица": "kamenitza", "загорка": "zagorka", "ариана": "ariana",
    "шуменско": "shumensko", "пиринско": "pirinsko", "старопрамен": "staropramen",
    "девин": "devin", "банкя": "bankya", "велинград": "velingrad",
    "горна баня": "gorna banya", "хелл": "хел hell", "ксиксо": "хихо xixo",
    "милка": "milka", "орео": "oreo", "тук": "tuc", "барни": "barni",
    "бейк ролс": "bake rolls", "севън дейс": "7 days 7days",
    "сникърс": "snickers", "марс": "mars", "туикс": "twix", "баунти": "bounty",
    "кит кат": "kitkat kit kat", "нескафе": "nescafe", "якобс": "jacobs",
    "липтон": "lipton", "нести": "nestea", "лото": "lotto",
    "чизи": "chizi cheezy", "юлкер": "ulker", "лаваца": "lavazza",
    "бианчи": "bianchi", "лоакер": "loacker", "лейс": "lays lay's",
    "чио": "chio", "мизо": "mizo", "фит спо": "fit spo fitspo",
    "към.": "шоколад", "ш-д": "шоколад", "б-ти": "бисквити", "б-ки": "бисквити",
    "кр-н": "кроасан", "ваф.": "вафла", "в-ла": "вафла", "б-с": "бонбони"
}

def normalize_text(text):
    if not text:
        return ""
    s = str(text).lower()
    s = re.sub(r'^\d{5,8}\s+', '', s)
    s = re.sub(r'/(?:x\s*)?\d+\s*(?:бр\.?)?/?$', '', s)
    for k, v in TRANSLIT_MAP.items():
        if k in s:
            s = s + " " + v
    s = re.sub(r'(\d+)[.,](\d+)\s*л\b', lambda m: f"{m.group(0)} {int(float(m.group(1)+'.'+m.group(2))*1000)}мл", s)
    s = re.sub(r'[^a-zа-я0-9\s]', ' ', s)
    return " ".join(s.split())

# --- ЗАРЕЖДАНЕ НА НОМЕНКЛАТУРА ---
@st.cache_data
def load_nomenclature(file_bytes=None, filename="nomenklatura.xls"):
    if file_bytes is not None:
        buf = io.BytesIO(file_bytes)
    elif os.path.exists("nomenklatura.xls"):
        buf = "nomenklatura.xls"
    elif os.path.exists("nomenklatura.xlsx"):
        buf = "nomenklatura.xlsx"
    elif os.path.exists("nomenklatura.csv"):
        buf = "nomenklatura.csv"
    else:
        return pd.DataFrame(columns=["code", "name", "barcode", "norm_name"])

    try:
        if str(filename).endswith(".csv") or (isinstance(buf, str) and buf.endswith(".csv")):
            df = pd.read_csv(buf)
        else:
            df = pd.read_excel(buf)
    except Exception:
        return pd.DataFrame(columns=["code", "name", "barcode", "norm_name"])

    cols = [str(c).strip() for c in df.columns]
    code_col = next((c for c in cols if "арт" in c.lower() or "код" in c.lower() or "code" in c.lower()), cols[0])
    name_col = next((c for c in cols if "име" in c.lower() or "наимен" in c.lower() or "name" in c.lower() or "артикул" in c.lower() and c != code_col), cols[1] if len(cols) > 1 else cols[0])
    bc_col = next((c for c in cols if "баркод" in c.lower() or "ean" in c.lower() or "barcode" in c.lower()), None)

    res = pd.DataFrame()
    res["code"] = df[code_col].astype(str).str.replace(r'\.0$', '', regex=True).str.strip()
    res["name"] = df[name_col].astype(str).str.strip()
    res["barcode"] = df[bc_col].astype(str).str.replace(r'\.0$', '', regex=True).str.strip() if bc_col else ""
    res = res[res["code"].notna() & (res["code"] != "") & (res["code"] != "nan")].drop_duplicates(subset=["code"]).reset_index(drop=True)
    res["norm_name"] = res["name"].apply(normalize_text)
    res["tokens"] = res["norm_name"].apply(lambda x: set(w for w in x.split() if len(w) >= 2))
    return res

def get_candidates_for_invoice(rows: List[InvoiceRow], nom_df: pd.DataFrame, rules_text: str, top_k_per_row: int = 12):
    selected_codes = set()
    for code in re.findall(r'(?:Арт\s*№|код)\s*(\d+)', rules_text, flags=re.IGNORECASE):
        selected_codes.add(code.strip())
    selected_codes.update(["1", "4", "10", "16"])

    for r in rows:
        q_norm = normalize_text(r.product_name)
        q_tokens = set(w for w in q_norm.split() if len(w) >= 2)
        if not q_tokens:
            continue
        scores = []
        for idx, nrow in nom_df.iterrows():
            ntokens = nrow["tokens"]
            if not ntokens:
                continue
            inter = len(q_tokens & ntokens)
            if inter > 0:
                score = inter / (len(q_tokens) ** 0.5 * len(ntokens) ** 0.5)
                scores.append((score, nrow["code"]))
        scores.sort(reverse=True)
        for _, c in scores[:top_k_per_row]:
            selected_codes.add(c)

    sub_df = nom_df[nom_df["code"].isin(selected_codes)]
    if len(sub_df) < 40:
        sub_df = pd.concat([sub_df, nom_df.head(60)]).drop_duplicates(subset=["code"])
    return sub_df

# --- СПЕЦИАЛНИ ПРЕИЗЧИСЛЕНИЯ И ПРАВИЛА ---
def apply_special_conversions(code: str, raw_name: str, qty: float, price_no_vat: float):
    name_l = (raw_name or "").lower()
    code_s = str(code or "").strip()

    # 1. Кафе Бианчи 1кг -> 140 бр. (код 1)
    if code_s == "1" or ("бианчи" in name_l and ("1кг" in name_l or "1 кг" in name_l or "1000" in name_l)) or ("bianchi" in name_l and ("1kg" in name_l or "1 kg" in name_l or "1000" in name_l)):
        return "1", round(qty * 140, 4), round(price_no_vat / 140.0, 6)

    # 2. Mizo barista 1л / Мляко 1л -> 20 бр. х 50мл (код 4)
    if code_s == "4" or ("mizo" in name_l and ("1л" in name_l or "1 л" in name_l or "1.0" in name_l)) or ("мляко" in name_l and ("1л" in name_l or "1 л" in name_l) and "50" not in name_l):
        return "4", round(qty * 20, 4), round(price_no_vat / 20.0, 6)

    # 3. Кафе Лаваца дози 100 бр.
    if ("лаваца" in name_l or "lavazza" in name_l) and ("100" in name_l):
        if qty < 50:
            return code_s, round(qty * 100, 4), round(price_no_vat / 100.0, 6)

    # 4. Мед 30 бр./15 гр.
    if "мед" in name_l and ("30" in name_l):
        if qty < 30:
            return code_s, round(qty * 30, 4), round(price_no_vat / 30.0, 6)

    # 5. Сметана айриш 10 бр./14гр.
    if ("сметана" in name_l and "айриш" in name_l) and ("10" in name_l):
        if qty <= 50:
            return code_s, round(qty * 10, 4), round(price_no_vat / 10.0, 6)

    return code_s, qty, price_no_vat

# --- GEMINI API ИЗВИКВАНИЯ ---
def get_gemini_client():
    api_key = st.secrets.get("GEMINI_API_KEY", "") if "GEMINI_API_KEY" in st.secrets else os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return None
    api_key = api_key.strip()
    if api_key.startswith("AQ."):
        return genai.Client(api_key=api_key, http_options=types.HttpOptions(api_version="v1alpha"))
    return genai.Client(api_key=api_key)

def call_gemini_with_fallback(client, contents, schema, temperature=0.0):
    models = ["gemini-3.1-flash-lite", "gemini-3-flash-preview"]
    last_err = None
    for m in models:
        for attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model=m,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=temperature,
                    )
                )
                return resp.text, m
            except Exception as e:
                last_err = e
                if "429" in str(e) or "503" in str(e) or "504" in str(e):
                    time.sleep(2 * (attempt + 1))
                else:
                    break
    raise RuntimeError(f"Gemini грешка: {last_err}")

def process_single_file(file_name: str, file_bytes: bytes, mime_type: str, nom_df: pd.DataFrame, rules_text: str):
    client = get_gemini_client()
    if not client:
        raise RuntimeError("Липсва GEMINI_API_KEY в Secrets!")

    if mime_type.startswith("image/"):
        img = Image.open(io.BytesIO(file_bytes)).convert("RGB")
        max_dim = 1400
        if max(img.size) > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        part = types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")
    else:
        part = types.Part.from_bytes(data=file_bytes, mime_type=mime_type)

    ocr_prompt = """Ти си експертен счетоводен OCR асистент. Извлечи ВСИЧКИ редове от стоковата таблица на тази фактура / стокова разписка.
КРИТИЧНИ ПРАВИЛА:
1. ДОСТАВЧИК: Винаги взимай фирмата ДОСТАВЧИК (издател), НИКОГА купувача СТЕО 17 ЕООД (ЕИК 205840843).
2. ПЪЛНОТА И ПОРЕДНОСТ: Прочети ВСЕКИ номериран ред от първия (1) до последния преди общата сума. Никога не сливай и не пропускай сходни редове (напр. различни вкусове или отделни бонус редове).
3. БОНУС / 100% ОТСТЪПКА: Ако редът има 100% търговска отстъпка, крайна сума 0.00 или под него има ред '-XX.XX' (100% Търг. Отстъпка), сложи unit_price_no_vat = 0.0 и is_bonus = true. Не добавяй самата отстъпка като отделен артикул!
4. КАШОНИ / СТЕКОВЕ: Ако на фактурата количеството е в кашони/стекове (напр. 1 или 2), а в името пише '/X 12/', '/X 6/', '/X 24/' и цената е за целия кашон, задай pieces_per_pack = 12 (или 6/24) и раздели единичната цена на pieces_per_pack. Ако количеството вече е в единични бройки, сложи pieces_per_pack = 1.
5. МАТЕМАТИКА: Провери за всеки ред: (raw_qty * pieces_per_pack) * unit_price_no_vat ≈ net_line_total."""

    raw_json, used_model = call_gemini_with_fallback(client, [part, ocr_prompt], InvoiceData, temperature=0.0)
    inv = InvoiceData.model_validate_json(raw_json)

    # Математическа самопроверка на количествата и цените
    cleaned_rows = []
    for r in inv.rows:
        qty = float(r.raw_qty) * max(1, int(r.pieces_per_pack))
        price = float(r.unit_price_no_vat)
        if r.is_bonus or (r.net_line_total is not None and abs(r.net_line_total) < 0.001):
            price = 0.0
        elif r.net_line_total is not None and r.net_line_total > 0 and price > 0:
            calc_total = qty * price
            if abs(calc_total - r.net_line_total) > 0.15:
                inferred_qty = round(r.net_line_total / price)
                if inferred_qty >= 1 and abs(inferred_qty * price - r.net_line_total) < 0.15:
                    qty = float(inferred_qty)
        cleaned_rows.append((r, qty, price))

    # Подбор на кандидати от номенклатурата
    cand_df = get_candidates_for_invoice([x[0] for x in cleaned_rows], nom_df, rules_text, top_k_per_row=12)
    catalog_lines = [f"{row['code']}: {row['name']}" for _, row in cand_df.iterrows()]
    catalog_str = "\n".join(catalog_lines)

    items_to_match = [
        f"Ред {idx}: {r.product_name} (баркод: {r.barcode or 'няма'})"
        for idx, (r, _, _) in enumerate(cleaned_rows)
    ]
    items_str = "\n".join(items_to_match)

    match_prompt = f"""Свържи всеки ред от фактурата с най-точния артикул (код) от дадения списък с номенклатура.
СПЕЦИАЛНИ ПРАВИЛА ОТ ПОТРЕБИТЕЛЯ (ЗАДЪЛЖИТЕЛНИ):
{rules_text}

ДОПЪЛНИТЕЛНИ ПРАВИЛА:
- Спазвай точния грамаж/милилитри (напр. 250мл != 500мл, 0.5л = 500мл, 120гр != 250гр).
- Използвай транслитерация (ХЕЛЛ=Хел, КСИКСО=Хихо, МОНСТЪР=Monster, ФЮЗТИЙ=Fuzetea, ЛОТО=Lotto, ЧИЗИ=Chizi, ЛАВАЦА=Lavazza, МИЗО=Mizo).
- Никога не свързвай храни/напитки с вестници, списания или нехранителни стоки.
- Ако няма добро съвпадение в списъка, върни matched_code = null.

НОМЕНКЛАТУРА (Код: Име):
{catalog_str}

РЕДОВЕ ОТ ФАКТУРАТА:
{items_str}"""

    match_json, _ = call_gemini_with_fallback(client, [match_prompt], MatchResponse, temperature=0.0)
    match_res = MatchResponse.model_validate_json(match_json)
    match_map = {m.row_index: (str(m.matched_code).strip() if m.matched_code else "") for m in match_res.matches}

    nom_lookup = dict(zip(nom_df["code"], nom_df["name"]))
    bc_lookup = {str(row["barcode"]).strip(): str(row["code"]).strip() for _, row in nom_df.iterrows() if str(row["barcode"]).strip() not in ("", "nan", "None")}

    table_rows = []
    for idx, (r, qty, price) in enumerate(cleaned_rows):
        code = match_map.get(idx, "")
        if not code and r.barcode and str(r.barcode).strip() in bc_lookup:
            code = bc_lookup[str(r.barcode).strip()]

        code, final_qty, final_price = apply_special_conversions(code, r.product_name, qty, price)
        art_name = nom_lookup.get(code, "")
        price_with_vat = round(final_price * 1.20, 4)

        table_rows.append({
            "№": idx + 1,
            "Артикул": art_name,
            "Количество": final_qty,
            "Доставна цена с ДДС": price_with_vat,
            "Доставна цена без ДДС": round(final_price, 4),
            "Артикулен номер": code,
            "_Проверка (Фактура -> Номенклатура)": r.product_name
        })

    return {
        "file_name": file_name,
        "invoice_number": inv.invoice_number,
        "currency": inv.currency,
        "supplier_name": inv.supplier_name,
        "supplier_eik": inv.supplier_eik,
        "model": used_model,
        "df": pd.DataFrame(table_rows)
    }

def build_export_excel(df: pd.DataFrame) -> bytes:
    export_df = pd.DataFrame({
        "Артикул": df["Артикул"],
        "Количество": df["Количество"],
        "Доставна цена с ДДС": df["Доставна цена с ДДС"],
        "Доставна цена без ДДС": df["Доставна цена без ДДС"],
        "Търговска отстъпка": 0.0,
        "Продажна цена с ДДС": 0.0,
        "Продажна цена без ДДС": 0.0,
        "Баркод": "",
        "Артикулен номер": df["Артикулен номер"],
        "Каталожен номер": "",
        "Партида": "",
        "Срок на годност": ""
    })
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        export_df.to_excel(writer, index=False, sheet_name="Import")
    return buf.getvalue()

# --- СТРАНИЧНО МЕНЮ ---
with st.sidebar:
    api_ok = bool(st.secrets.get("GEMINI_API_KEY", "") if "GEMINI_API_KEY" in st.secrets else os.environ.get("GEMINI_API_KEY", ""))
    st.markdown(f"Google Gemini API Key: {'Активен ✅' if api_ok else 'Липсва ❌'}")

    st.subheader("1. Номенклатура")
    uploaded_nom = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    if uploaded_nom is not None:
        nom_df = load_nomenclature(uploaded_nom.getvalue(), uploaded_nom.name)
    else:
        nom_df = load_nomenclature()
    st.info(f"Използва се локален nomenklatura.xls ({len(nom_df)} артикула)")

    st.subheader("2. Специални правила (Памет)")
    if "rules_text" not in st.session_state:
        st.session_state["rules_text"] = load_rules()

    rules_input = st.text_area("Правила за съответствия и изключения:", value=st.session_state["rules_text"], height=160)
    if st.button("Запази правилата завинаги"):
        st.session_state["rules_text"] = rules_input
        ok, msg = save_rules(rules_input)
        if ok:
            st.success(msg)
        else:
            st.error(msg)

    st.download_button("Изтегли обновения rules.txt", data=st.session_state["rules_text"], file_name="rules.txt", mime="text/plain")

    st.subheader("3. Връзка с I-CASH (Чернова)")
    icash_url = st.text_input("I-CASH API URL", value="https://v4.icash.bg/clientapi/v1")
    if st.button("Свържи се с I-CASH"):
        try:
            api_k = st.secrets["ICASH_API_KEY"].strip()
            sec_k = st.secrets["ICASH_SECRET_KEY"].strip()
            wh_id = str(st.secrets.get("ICASH_STOCK_ID", "20956")).strip()
            usr_id = str(st.secrets.get("ICASH_USER_ID", "2")).strip()
            client = ICashClient(
                api_key=api_k,
                secret_key=sec_k,
                warehouse_id=wh_id,
                user_id=usr_id,
                base_url=icash_url.strip()
            )
            client.login()
            suppliers = client.get_suppliers()
            st.session_state["icash_client"] = client
            st.session_state["icash_suppliers"] = suppliers
            st.success("Успешна връзка с I-CASH!")
        except Exception as e:
            st.error(f"Грешка при вход: {e}")

# --- ОСНОВЕН ЕКРАН ---
st.title("Автоматичен импорт на фактури")

uploaded_files = st.file_uploader(
    "Качете снимки или PDF на фактури (може и няколко наведнъж)",
    type=["png", "jpg", "jpeg", "webp", "pdf"],
    accept_multiple_files=True
)

if st.button("Генерирай файлове за импорт", type="primary"):
    if not uploaded_files:
        st.warning("Моля, качете поне един файл!")
    else:
        start_t = time.time()
        progress_bar = st.progress(0)
        status_txt = st.empty()
        total_f = len(uploaded_files)
        results = [None] * total_f

        with ThreadPoolExecutor(max_workers=min(4, total_f)) as executor:
            future_to_idx = {
                executor.submit(
                    process_single_file,
                    f.name,
                    f.getvalue(),
                    f.type or "image/jpeg",
                    nom_df,
                    st.session_state["rules_text"]
                ): idx
                for idx, f in enumerate(uploaded_files)
            }
            done_count = 0
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                done_count += 1
                status_txt.text(f"Обработени {done_count} от {total_f} документа...")
                progress_bar.progress(done_count / total_f)
                try:
                    results[idx] = future.result()
                except Exception as e:
                    st.error(f"Грешка при {uploaded_files[idx].name}: {e}")

        st.session_state["processed_docs"] = [r for r in results if r is not None]
        elapsed = round(time.time() - start_t, 1)
        status_txt.success(f"Готово! Обработени {len(st.session_state['processed_docs'])} документа за {elapsed} сек.")

# --- ПОКАЗВАНЕ НА РЕЗУЛТАТИТЕ ---
if "processed_docs" in st.session_state and st.session_state["processed_docs"]:
    docs = st.session_state["processed_docs"]
    nom_options = [f"{r['code']} - {r['name']}" for _, r in nom_df.iterrows()]
    nom_lookup = dict(zip(nom_df["code"], nom_df["name"]))

    for d_idx, doc in enumerate(docs):
        st.markdown("---")
        st.subheader(f"Документ {d_idx + 1}/{len(docs)}: Фактура No {doc['invoice_number']} ({doc['file_name']})")
        st.caption(f"Валута: {doc['currency']} | Модел: {doc['model']} | Разчетен доставчик: {doc['supplier_name']} | ЕИК: {doc['supplier_eik']}")

        df = doc["df"]

        with st.expander("🔍 Бързо търсене в номенклатурата и запомняне занапред:", expanded=True):
            c1, c2, c3 = st.columns([2, 2, 1])
            row_choices = [f"Ред {r['№']}: {r['_Проверка (Фактура -> Номенклатура)']}" for _, r in df.iterrows()]
            sel_row_str = c1.selectbox("1. Избери ред от фактурата:", row_choices, key=f"sel_r_{d_idx}")
            sel_nom_str = c2.selectbox("2. Търси по име или Арт №:", nom_options, index=None, placeholder="Choose an option", key=f"sel_n_{d_idx}")
            if c3.button("Приложи и запомни", key=f"btn_mem_{d_idx}"):
                if sel_row_str and sel_nom_str:
                    r_num = int(re.search(r'Ред (\d+):', sel_row_str).group(1))
                    inv_prod_name = df.loc[df["№"] == r_num, "_Проверка (Фактура -> Номенклатура)"].values[0]
                    chosen_code = sel_nom_str.split(" - ")[0].strip()
                    chosen_name = nom_lookup.get(chosen_code, "")

                    df.loc[df["№"] == r_num, "Артикулен номер"] = chosen_code
                    df.loc[df["№"] == r_num, "Артикул"] = chosen_name
                    st.session_state["processed_docs"][d_idx]["df"] = df

                    new_rule = f"- '{inv_prod_name}' влиза под Арт № {chosen_code} ({chosen_name})."
                    if new_rule not in st.session_state["rules_text"]:
                        st.session_state["rules_text"] = st.session_state["rules_text"].rstrip() + "\n" + new_rule + "\n"
                        ok, msg = save_rules(st.session_state["rules_text"])
                        if ok:
                            st.success(f"Приложено и {msg}")
                        else:
                            st.warning(f"Приложено на екрана, но: {msg}")
                    st.rerun()

        table_height = (len(df) + 1) * 35 + 12
        edited_df = st.data_editor(
            df,
            use_container_width=True,
            hide_index=True,
            height=table_height,
            disabled=["№"],
            key=f"editor_{d_idx}"
        )
        for i, r in edited_df.iterrows():
            c_val = str(r["Артикулен номер"]).strip()
            if c_val in nom_lookup and not str(r["Артикул"]).strip():
                edited_df.at[i, "Артикул"] = nom_lookup[c_val]
        st.session_state["processed_docs"][d_idx]["df"] = edited_df

        col_dl, col_ic = st.columns([1, 2])
        excel_bytes = build_export_excel(edited_df)
        col_dl.download_button(
            f"Изтегли import_{doc['invoice_number']}.xlsx",
            data=excel_bytes,
            file_name=f"import_{doc['invoice_number']}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dl_{d_idx}"
        )

        if "icash_client" in st.session_state and "icash_suppliers" in st.session_state:
            suppliers_dict = st.session_state["icash_suppliers"]
            sup_options = [f"{sid} - {sname}" for sid, sname in suppliers_dict.items()]
            default_sup_id = SUPPLIER_EIK_MAP.get(str(doc["supplier_eik"]).strip(), "")
            default_idx = next((i for i, opt in enumerate(sup_options) if opt.startswith(f"{default_sup_id} - ")), 0)
            chosen_sup = col_ic.selectbox("Доставчик в I-CASH:", sup_options, index=default_idx, key=f"sup_{d_idx}")
            st.session_state["processed_docs"][d_idx]["chosen_supplier_id"] = chosen_sup.split(" - ")[0].strip()

            if col_ic.button(f"Изпрати Фактура No {doc['invoice_number']} като ЧЕРНОВА в I-CASH", key=f"send_one_{d_idx}"):
                try:
                    client = st.session_state["icash_client"]
                    sup_id = st.session_state["processed_docs"][d_idx]["chosen_supplier_id"]
                    res_msg = client.create_purchase_draft(sup_id, doc["invoice_number"], edited_df)
                    st.success(f"Успешно създадена чернова в I-CASH: {res_msg}")
                except Exception as e:
                    st.error(f"Грешка при запис в I-CASH: {e}")

    # МАСОВО ЗАПИСВАНЕ НА ВСИЧКИ ЧЕРНОВИ НАВЕДНЪЖ
    if len(docs) >= 2 and "icash_client" in st.session_state:
        st.markdown("---")
        if st.button(f"🚀 Запиши ВСИЧКИ {len(docs)} фактури като отделни ЧЕРНОВИ в I-CASH наведнъж", type="primary"):
            client = st.session_state["icash_client"]
            for d_idx, doc in enumerate(docs):
                try:
                    sup_id = doc.get("chosen_supplier_id") or SUPPLIER_EIK_MAP.get(str(doc["supplier_eik"]).strip(), "99")
                    res_msg = client.create_purchase_draft(sup_id, doc["invoice_number"], doc["df"])
                    st.success(f"Документ {d_idx + 1} (Фактура {doc['invoice_number']}): {res_msg}")
                except Exception as e:
                    st.error(f"Документ {d_idx + 1} (Фактура {doc['invoice_number']}): Грешка -> {e}")
