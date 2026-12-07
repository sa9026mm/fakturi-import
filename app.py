import os
import io
import re
import json
import time
import base64
import urllib.request
import urllib.error
import pandas as pd
import streamlit as st
from PIL import Image
from pydantic import BaseModel, Field
from typing import List, Optional
from google import genai
from google.genai import types
from icash_api import ICashClient

st.set_page_config(page_title="Автоматичен импорт на фактури", layout="wide")

GITHUB_REPO = "sa9026mm/fakturi-import"
GITHUB_RULES_PATH = "rules.txt"

def load_secret(key: str, default: str = "") -> str:
    try:
        if key in st.secrets:
            return str(st.secrets[key]).strip()
    except Exception:
        pass
    return os.environ.get(key, default).strip()

GEMINI_API_KEY = load_secret("GEMINI_API_KEY")
ICASH_API_KEY = load_secret("ICASH_API_KEY")
ICASH_SECRET_KEY = load_secret("ICASH_SECRET_KEY")
ICASH_STOCK_ID = load_secret("ICASH_STOCK_ID", "20956")
ICASH_USER_ID = load_secret("ICASH_USER_ID", "2")
GITHUB_TOKEN = load_secret("GITHUB_TOKEN")

def save_rules_to_github(rules_content: str) -> tuple[bool, str]:
    if not GITHUB_TOKEN:
        return False, "Липсва GITHUB_TOKEN в Secrets."
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{GITHUB_RULES_PATH}"
    headers = {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "Streamlit-Fakturi-App",
        "Content-Type": "application/json",
    }
    sha = None
    try:
        req_get = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req_get, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            sha = data.get("sha")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return False, f"Грешка при четене от GitHub: HTTP {e.code}"
    except Exception as e:
        return False, f"Грешка при връзка с GitHub: {e}"

    payload = {
        "message": "Update rules.txt from Streamlit app",
        "content": base64.b64encode(rules_content.encode("utf-8")).decode("ascii"),
    }
    if sha:
        payload["sha"] = sha

    try:
        req_put = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="PUT"
        )
        with urllib.request.urlopen(req_put, timeout=15) as resp:
            if resp.status in (200, 201):
                return True, "Запазено завинаги в GitHub!"
            return False, f"Неочакван статус от GitHub: {resp.status}"
    except Exception as e:
        return False, f"Грешка при запис в GitHub: {e}"

def load_rules_text() -> str:
    if os.path.exists(GITHUB_RULES_PATH):
        try:
            with open(GITHUB_RULES_PATH, "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            pass
    return (
        "- Всички разфасовки 3л на Шато Карнобат влизат под Арт № 10.\n"
        "- Всички сортове Вино Сайкъл 750мл влизат под Арт № 18.\n"
        "- Трапезна вода Сердика липсва в номенклатурата -> остави Арт № празно.\n"
    )

if "rules_text" not in st.session_state:
    st.session_state["rules_text"] = load_rules_text()

@st.cache_data(show_spinner=False)
def load_nomenclature(file_bytes: bytes | None, filename: str) -> pd.DataFrame:
    if file_bytes is not None:
        bio = io.BytesIO(file_bytes)
        if filename.lower().endswith(".csv"):
            df = pd.read_csv(bio)
        else:
            df = pd.read_excel(bio)
    elif os.path.exists("nomenklatura.xls"):
        df = pd.read_excel("nomenklatura.xls")
    elif os.path.exists("nomenklatura.xlsx"):
        df = pd.read_excel("nomenklatura.xlsx")
    elif os.path.exists("nomenklatura.csv"):
        df = pd.read_csv("nomenklatura.csv")
    else:
        return pd.DataFrame(columns=["art_no", "name", "barcode"])

    cols = list(df.columns)
    art_col = next((c for c in cols if any(k in str(c).lower() for k in ["номер", "код", "art", "no", "№"])), cols[0])
    name_col = next((c for c in cols if any(k in str(c).lower() for k in ["име", "артикул", "наименование", "name"])), cols[1] if len(cols) > 1 else cols[0])
    bar_col = next((c for c in cols if any(k in str(c).lower() for k in ["баркод", "barcode", "ean"])), None)

    out = pd.DataFrame()
    out["art_no"] = df[art_col].astype(str).str.replace(r"\.0$", "", regex=True).str.strip()
    out["name"] = df[name_col].astype(str).str.strip()
    out["barcode"] = df[bar_col].astype(str).str.replace(r"\.0$", "", regex=True).str.strip() if bar_col else ""
    out = out[out["art_no"].notna() & (out["art_no"] != "") & (out["art_no"] != "nan")].drop_duplicates(subset=["art_no"])
    return out.reset_index(drop=True)

def clean_invoice_item_name(name: str) -> str:
    s = str(name).strip()
    s = re.sub(r"^\d{5,8}\s+", "", s)
    s = re.sub(r"/\s*\d{1,3}\s*$", "", s)
    s = re.sub(r"\bВ-ЛА\b", "Вафла", s, flags=re.IGNORECASE)
    s = re.sub(r"\bВ\.НАЯ\b", "Вафла Ная", s, flags=re.IGNORECASE)
    s = re.sub(r"\bБ\.ЕМИ\b", "Бисквити Еми", s, flags=re.IGNORECASE)
    s = re.sub(r"\bБ\.ЛОКУМКИ\b", "Бисквити Локумки", s, flags=re.IGNORECASE)
    s = re.sub(r"\bТЕЧ\.ШОКОЛАД\b", "Течен шоколад", s, flags=re.IGNORECASE)
    return s.strip()

def check_rules_and_barcode(doc_name: str, barcode: str, rules_txt: str, nom_df: pd.DataFrame):
    if barcode and barcode not in ("", "None", "null"):
        b_clean = re.sub(r"\D", "", str(barcode))
        if len(b_clean) >= 8 and not nom_df.empty:
            m = nom_df[nom_df["barcode"].str.contains(b_clean, na=False)]
            if not m.empty:
                return str(m.iloc[0]["art_no"]), str(m.iloc[0]["name"])

    doc_low = doc_name.lower()
    for line in rules_txt.splitlines():
        line_clean = line.strip().lstrip("-•*").strip()
        if not line_clean:
            continue
        m_art = re.search(r"(?:арт\.?\s*№?|код)\s*(\d+)", line_clean, flags=re.IGNORECASE)
        if not m_art:
            continue
        art_id = m_art.group(1)
        if "липсва" in line_clean.lower() or "празно" in line_clean.lower():
            continue
        left_part = re.split(r"->|=>|влиза|под\s+арт|под\s+код", line_clean, maxsplit=1, flags=re.IGNORECASE)[0]
        keywords = [w for w in re.findall(r"[а-яa-z0-9]{3,}", left_part.lower()) if w not in ("всички", "разфасовки", "сортове", "артикул", "артикули")]
        if keywords and all(k in doc_low for k in keywords):
            nom_match = nom_df[nom_df["art_no"] == art_id]
            nom_name = str(nom_match.iloc[0]["name"]) if not nom_match.empty else ""
            return art_id, nom_name
    return None, None

def apply_custom_unit_conversions(doc_name: str, art_no: str | None, nom_name: str, qty: float, price_no_vat: float, nom_df: pd.DataFrame):
    low = f"{doc_name} {nom_name}".lower()
    art_str = str(art_no).strip() if art_no else ""

    # 1. Кафе Бианчи 1кг -> 140 бр. от код 1
    if art_str == "1" or ("бианчи" in low and ("1кг" in low or "1 кг" in low or "1000" in low)):
        if qty > 0 and price_no_vat > 0.5:
            m1 = nom_df[nom_df["art_no"] == "1"]
            n1 = str(m1.iloc[0]["name"]) if not m1.empty else "Кафе Бианчи"
            return "1", n1, round(qty * 140, 4), round(price_no_vat / 140.0, 4)

    # 2. Мляко 1л (вкл. Mizo barista 1л / UHT 1л) -> 20 бр. от код 4 (Мляко 50мл)
    if art_str == "4" or (("мляко" in low or "mizo" in low or "barista" in low or "uht" in low) and ("1л" in low or "1 л" in low or "1000" in low)):
        if qty > 0 and price_no_vat > 0.25:
            m4 = nom_df[nom_df["art_no"] == "4"]
            n4 = str(m4.iloc[0]["name"]) if not m4.empty else "Мляко 50мл"
            return "4", n4, round(qty * 20, 4), round(price_no_vat / 20.0, 4)

    # 3. Кафе Лаваца дози 100 бр. -> qty * 100, price / 100
    if "лаваца" in low and "дози" in low and "100" in low:
        if qty > 0 and price_no_vat > 1.0:
            return art_no, nom_name, round(qty * 100, 4), round(price_no_vat / 100.0, 4)

    # 4. Мед 30 бр./15 гр. -> qty * 30, price / 30
    if "мед" in low and "30" in low and ("15" in low or "бр" in low):
        if qty > 0 and price_no_vat > 0.3:
            return art_no, nom_name, round(qty * 30, 4), round(price_no_vat / 30.0, 4)

    # 5. Сметана Айриш 10 бр. -> qty * 10, price / 10
    if "сметана" in low and ("айриш" in low or "irish" in low) and "10" in low:
        if qty > 0 and price_no_vat > 0.2:
            return art_no, nom_name, round(qty * 10, 4), round(price_no_vat / 10.0, 4)

    return art_no, nom_name, qty, price_no_vat

class InvoiceRow(BaseModel):
    invoice_row_no: int = Field(description="Поредният номер на реда от колона N / № на фактурата (1, 2, 3...)")
    name: str = Field(description="Точното наименование на артикула от фактурата")
    barcode: Optional[str] = Field(default="", description="Баркод на артикула, ако е изписан")
    raw_qty: float = Field(description="Количеството, изписано в колона Количество/Брой на фактурата")
    pieces_per_pack: int = Field(default=1, description="Брой единични бройки в стек/кашон САМО АКО фактурата таксува на стек/кашон (напр. /X 6/, /X 12/, /X 24/ и цената в колоната е за целия стек). Ако цената е за 1 брой, остави 1.")
    unit_price_no_vat: float = Field(description="Единична доставна цена БЕЗ ДДС за 1 бройка (след всички отстъпки). Ако отстъпката е 100% или сумата е 0.00, напиши 0.")
    net_line_total: float = Field(default=0.0, description="Крайната нетна стойност на реда БЕЗ ДДС от колона Стойност/Сума")

class InvoiceData(BaseModel):
    invoice_number: str = Field(default="", description="Номер на фактурата/документа")
    supplier_name: str = Field(default="", description="Име на фирмата ДОСТАВЧИК (издател на фактурата). НИКОГА не взимай СТЕО 17 ЕООД.")
    supplier_eik: str = Field(default="", description="ЕИК/Булстат на ДОСТАВЧИКА. НИКОГА 205840843.")
    currency: str = Field(default="EUR", description="Валута на документа (EUR или BGN)")
    prices_include_vat: bool = Field(default=False, description="True само ако цените в редовете са с включен ДДС")
    rows: List[InvoiceRow]

class MatchItem(BaseModel):
    row_index: int
    matched_art_no: Optional[str] = Field(default=None, description="Точният Арт № от номенклатурата или null ако няма добро съвпадение")

class MatchResponse(BaseModel):
    matches: List[MatchItem]

def get_gemini_client():
    return genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(api_version="v1alpha", headers={"x-goog-api-key": GEMINI_API_KEY}),
    )

def generate_with_fallback(client, contents, schema, primary_model="gemini-3.1-flash-lite"):
    models_to_try = [primary_model]
    if primary_model != "gemini-3.1-flash-lite":
        models_to_try.append("gemini-3.1-flash-lite")
    else:
        models_to_try.append("gemini-3-flash-preview")

    last_err = None
    for model_name in models_to_try:
        for attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=0.05,
                    ),
                )
                return resp.text, model_name
            except Exception as e:
                last_err = e
                time.sleep(2.0)
    raise last_err

def prepare_file_part(uploaded_file):
    data = uploaded_file.getvalue()
    fname = uploaded_file.name.lower()
    if fname.endswith(".pdf"):
        return types.Part.from_bytes(data=data, mime_type="application/pdf")
    img = Image.open(io.BytesIO(data)).convert("RGB")
    max_dim = 1400
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")

def extract_invoice(client, file_part) -> tuple[InvoiceData, str]:
    prompt = """
Извлечи ВСИЧКИ редове от тази фактура/стокова разписка последователно от ред 1 до последния ред преди общата сума.
ВАЖНИ ПРАВИЛА:
1. ДОСТАВЧИК: Вземи фирмата ИЗДАТЕЛ (Доставчик). НИКОГА не взимай получателя СТЕО 17 ЕООД (ЕИК 205840843).
2. ПЪЛНОТА И ПОРЕДНОСТ: Прочети всеки номериран ред (1, 2, 3...) поотделно. Не пропускай и не сливай сходни редове (напр. различни вкусове Лоакер Тортина или отделни редове за 10 бр. и 2 бр. Чио Чипс).
3. СТЕКОВЕ И КАШОНИ:
   - Ако в името има /X 6/, /X 12/, /X 24/ и цената в колоната е за ЦЕЛИЯ стек/кашон (напр. Водка Флирт 0.5л /X 6/ с к-во 3 стека и цена 19.48 за стек), задай raw_qty=3, pieces_per_pack=6, unit_price_no_vat = 19.48 / 6 = 3.2467.
   - Ако цената в колоната вече е за 1 бройка (напр. Лото 75гр /X 24/ с к-во 10 бр. и цена 0.52 за 1 бр.), задай raw_qty=10, pieces_per_pack=1, unit_price_no_vat=0.52.
4. 100% ОТСТЪПКИ И БОНУС РЕДОВЕ:
   - Ако под артикула има ред '100% Търг. Отстъпка' с отрицателна сума, равна на реда над него, или колона 'Арт. отст %' = 100.00 / 'Сума' = 0.00, задай unit_price_no_vat = 0 и net_line_total = 0. Не създавай отделен ред за самата отстъпка.
5. МАТЕМАТИЧЕСКА ПРОВЕРКА: Увери се, че raw_qty * pieces_per_pack * unit_price_no_vat отговаря на крайната стойност на реда (net_line_total).
"""
    raw_json, used_model = generate_with_fallback(client, [file_part, prompt], InvoiceData, primary_model="gemini-3.1-flash-lite")
    return InvoiceData.model_validate_json(raw_json), used_model

def match_items_with_nomenclature(client, rows: List[InvoiceRow], nom_df: pd.DataFrame, rules_txt: str) -> dict[int, str]:
    if nom_df.empty or not rows:
        return {}
    catalog_lines = [f"{r.art_no}: {r.name}" for r in nom_df.itertuples()]
    catalog_str = "\n".join(catalog_lines)

    items_to_match = []
    for idx, r in enumerate(rows):
        cleaned = clean_invoice_item_name(r.name)
        items_to_match.append(f"row_index={idx} | Фактура: {r.name} (Изчистено: {cleaned})")
    items_str = "\n".join(items_to_match)

    prompt = f"""
Свържи всеки артикул от фактурата с най-точния Арт № от номенклатурата по-долу.

СПЕЦИАЛНИ ПРАВИЛА ОТ ПОТРЕБИТЕЛЯ:
{rules_txt}

КРИТИЧНИ ПРАВИЛА ЗА СЪВПАДЕНИЕ:
1. ТРАНСЛИТЕРАЦИЯ КИРИЛИЦА <-> ЛАТИНИЦА: МОНСТЪР=Monster, ФЮЗТИЙ=Fuzetea, ХЕЛЛ=Хел/Hell, КСИКСО=Хихо/Xixo, АЙС КОФИ=Хел Кафе, ЛОТО=Lotto, ЧИЗИ=Chizi/Cheezy, ЮЛКЕР=Ulker, ДЕЛОС=Delos, ЛОАКЕР=Loacker, МИЗО=Mizo.
2. ТОЧЕН ГРАМАЖ И ОБЕМ:
   - ВОДКА ФЛИРТ 0.5л -> Водка Флирт 500мл (НИКОГА 700мл и НИКОГА овкусена 200мл!).
   - ХЕЛЛ 250 МЛ. -> Енергийна напитка Хел 250мл. (Арт № 388, НЕ 500мл).
   - КСИКСО СТУДЕН ЧАЙ 250 МЛ. -> Хихо 250мл. (Арт № 2346).
   - Б-С ЧЕРНОМОРЕЦ ПОРТ. 120гр -> Бисквити Черноморец 120гр (Арт № 2526, заради грамажа 120гр).
   - ВА Б.ЕМИ МЛЕЧЕН КРЕМ 180гр -> Еми Млечен Крем 200гр (Арт № 484).
   - ВА Б.ЛОКУМКИ 150гр -> Суит + Локумки 150гр (Арт № 3266).
   - ВА ГРИЗИНИ ЛИМЕЦ / САЛЦА МАК 220гр -> Гризини Салца Стикс 250гр (Арт № 669).
   - ЕТА СОЛЕТИ ПУКАЩИ 50гр -> Солети Ети пукащи 50гр (Арт № 2406).
   - ЛИНЦЕР ТЕЧ.ШОКОЛАД 50гр -> Линцер Жилиани 50гр (Арт № 583).
   - MIZO barista 1л (и всяко мляко 1л) -> Мляко 50мл (Арт № 4).
3. ЗАБРАНА ЗА НЕСВЪРЗАНИ КАТЕГОРИИ: Никога не свързвай солени бисквити/крекери (Чизи/Юлкер) с шоколад, нито храни с вестници/списания/цигари. Ако няма добро съвпадение в номенклатурата, върни null.

НОМЕНКЛАТУРА (Арт №: Име):
{catalog_str}

АРТИКУЛИ ЗА СВЪРЗВАНЕ:
{items_str}
"""
    raw_json, _ = generate_with_fallback(client, [prompt], MatchResponse, primary_model="gemini-3.1-flash-lite")
    parsed = MatchResponse.model_validate_json(raw_json)
    return {m.row_index: str(m.matched_art_no).strip() for m in parsed.matches if m.matched_art_no and str(m.matched_art_no).strip() not in ("", "None", "null")}

def build_export_df(rows_list: list[dict]) -> pd.DataFrame:
    export_rows = []
    for r in rows_list:
        qty = float(r.get("Kоличество", 0) or 0)
        p_no_vat = float(r.get("Доставна цена без ДДС", 0) or 0)
        p_vat = float(r.get("Доставна цена с ДДС", 0) or 0)
        export_rows.append({
            "Артикул": r.get("Артикул", ""),
            "Kоличество": qty,
            "Доставна цена с ДДС": p_vat,
            "Доставна цена без ДДС": p_no_vat,
            "Сума с ДДС": round(qty * p_vat, 4),
            "Сума без ДДС": round(qty * p_no_vat, 4),
            "ДДС (%)": 20,
            "Мярка": "бр.",
            "Артикулен номер": r.get("Артикулен номер", ""),
            "Баркод": "",
            "Партида": "",
            "Срок на годност": "",
        })
    return pd.DataFrame(export_rows)

def to_excel_bytes(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Import")
    return buf.getvalue()

# --- SIDEBAR ---
with st.sidebar:
    st.header("Настройки")
    if GEMINI_API_KEY:
        st.success("Google Gemini API Key: Активен")
    else:
        st.error("Липсва GEMINI_API_KEY в Secrets!")

    st.subheader("1. Номенклатура")
    nom_upload = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    nom_df = load_nomenclature(nom_upload.getvalue() if nom_upload else None, nom_upload.name if nom_upload else "")
    if not nom_df.empty:
        st.info(f"Използва се локален nomenklatura.xls ({len(nom_df)} артикула)")
    else:
        st.warning("Няма заредена номенклатура.")

    st.subheader("2. Специални правила (Памет)")
    edited_rules = st.text_area("Правила за съответствия и изключения:", value=st.session_state["rules_text"], height=160)
    if st.button("Запази правилата завинаги"):
        st.session_state["rules_text"] = edited_rules
        ok, msg = save_rules_to_github(edited_rules)
        if ok:
            st.success(msg)
        else:
            st.error(msg)

    st.download_button(
        "Изтегли обновения rules.txt",
        data=st.session_state["rules_text"].encode("utf-8"),
        file_name="rules.txt",
        mime="text/plain",
    )

    st.subheader("3. Връзка с I-CASH (Чернова)")
    icash_url = st.text_input("I-CASH API URL", value="https://v4.icash.bg/clientapi/v1")
    if st.button("Свържи се с I-CASH"):
        try:
            client_icash = ICashClient(
                ICASH_API_KEY,
                ICASH_SECRET_KEY,
                int(ICASH_STOCK_ID or 20956),
                int(ICASH_USER_ID or 2),
                base_url=icash_url,
            )
            warehouses = client_icash.get_warehouses()
            cash_registers = client_icash.get_cash_registers()
            suppliers = client_icash.get_suppliers()
            st.session_state["icash_client"] = client_icash
            st.session_state["icash_warehouses"] = warehouses
            st.session_state["icash_registers"] = cash_registers
            st.session_state["icash_suppliers"] = suppliers
            st.success("Успешна връзка с I-CASH!")
        except Exception as e:
            st.error(f"Грешка при вход: {e}")

# --- MAIN PAGE ---
st.title("Автоматичен импорт на фактури")
uploaded_files = st.file_uploader(
    "Качете снимки или PDF на фактури (може и няколко наведнъж)",
    type=["png", "jpg", "jpeg", "webp", "pdf"],
    accept_multiple_files=True,
)

if st.button("Генерирай файлове за импорт", type="primary"):
    if not uploaded_files:
        st.warning("Моля, качете поне един файл.")
    elif not GEMINI_API_KEY:
        st.error("Липсва GEMINI_API_KEY.")
    else:
        g_client = get_gemini_client()
        processed_docs = []
        prog = st.progress(0)
        status_box = st.empty()

        for idx, up_file in enumerate(uploaded_files):
            status_box.info(f"Обработка на документ {idx + 1} от {len(uploaded_files)}: {up_file.name}...")
            try:
                f_part = prepare_file_part(up_file)
                inv_data, used_model = extract_invoice(g_client, f_part)
                ai_matches = match_items_with_nomenclature(g_client, inv_data.rows, nom_df, st.session_state["rules_text"])

                rows_table = []
                for r_i, r in enumerate(inv_data.rows):
                    rule_art, rule_name = check_rules_and_barcode(r.name, r.barcode or "", st.session_state["rules_text"], nom_df)
                    matched_art = rule_art if rule_art is not None else ai_matches.get(r_i)
                    matched_name = rule_name or ""
                    if matched_art and not matched_name and not nom_df.empty:
                        m_row = nom_df[nom_df["art_no"] == str(matched_art)]
                        if not m_row.empty:
                            matched_name = str(m_row.iloc[0]["name"])

                    total_qty = round(float(r.raw_qty) * max(1, int(r.pieces_per_pack)), 4)
                    p_no_vat = float(r.unit_price_no_vat)
                    if inv_data.prices_include_vat and p_no_vat > 0:
                        p_no_vat = p_no_vat / 1.2

                    # Математическа самопроверка срещу net_line_total
                    if r.net_line_total > 0 and p_no_vat > 0 and total_qty > 0:
                        expected_total = total_qty * p_no_vat
                        if abs(expected_total - r.net_line_total) > 0.15:
                            calc_qty = round(r.net_line_total / p_no_vat)
                            if calc_qty > 0 and abs(calc_qty * p_no_vat - r.net_line_total) <= 0.08:
                                total_qty = float(calc_qty)

                    matched_art, matched_name, total_qty, p_no_vat = apply_custom_unit_conversions(
                        r.name, matched_art, matched_name, total_qty, p_no_vat, nom_df
                    )
                    p_vat = round(p_no_vat * 1.2, 4) if p_no_vat > 0 else 0.0

                    rows_table.append({
                        "№": r_i + 1,
                        "Артикул": matched_name if matched_name else r.name,
                        "Kоличество": total_qty,
                        "Доставна цена с ДДС": p_vat,
                        "Доставна цена без ДДС": round(p_no_vat, 4),
                        "Артикулен номер": matched_art if matched_art else "",
                        "_Проверка (Фактура -> Номенклатура)": r.name,
                    })

                processed_docs.append({
                    "filename": up_file.name,
                    "invoice_number": inv_data.invoice_number or up_file.name.rsplit(".", 1)[0],
                    "supplier_name": inv_data.supplier_name,
                    "supplier_eik": inv_data.supplier_eik,
                    "currency": inv_data.currency,
                    "model": used_model,
                    "rows": rows_table,
                })
            except Exception as e:
                st.error(f"Грешка при обработка на {up_file.name}: {e}")

            prog.progress((idx + 1) / len(uploaded_files))
            if idx < len(uploaded_files) - 1:
                time.sleep(1.5)

        status_box.empty()
        st.session_state["processed_docs"] = processed_docs

def find_best_supplier_index(suppliers: list[dict], sup_name: str, sup_eik: str) -> int:
    if not suppliers:
        return 0
    eik_clean = re.sub(r"\D", "", str(sup_eik or ""))
    if len(eik_clean) >= 9:
        for i, s in enumerate(suppliers):
            s_eik = re.sub(r"\D", "", str(s.get("bulstat", "") or s.get("eik", "") or ""))
            if eik_clean in s_eik or s_eik in eik_clean:
                return i
    name_tokens = [t for t in re.findall(r"[а-яa-z0-9]{3,}", str(sup_name or "").lower()) if t not in ("еоод", "оод", "еад", "ад", "ет", "българия")]
    if name_tokens:
        best_i, best_score = 0, 0
        for i, s in enumerate(suppliers):
            s_low = str(s.get("name", "")).lower()
            score = sum(1 for t in name_tokens if t in s_low)
            if score > best_score:
                best_score = score
                best_i = i
        if best_score > 0:
            return best_i
    return 0

if "processed_docs" in st.session_state and st.session_state["processed_docs"]:
    docs = st.session_state["processed_docs"]
    nom_options = [f"{r.art_no} - {r.name}" for r in nom_df.itertuples()] if not nom_df.empty else []

    for d_idx, doc in enumerate(docs):
        st.markdown("---")
        st.subheader(f"Документ {d_idx + 1}/{len(docs)}: Фактура No {doc['invoice_number']} ({doc['filename']})")
        st.caption(f"Валута: {doc['currency']} | Модел: {doc['model']} | Разчетен доставчик: {doc['supplier_name']} | ЕИК: {doc['supplier_eik']}")

        rows_data = doc["rows"]
        if not rows_data:
            st.warning("Няма разчетени редове за този документ.")
            continue

        st.markdown("**Бързо търсене в номенклатурата и запомняне занапред:**")
        c1, c2, c3 = st.columns([2, 3, 1])
        with c1:
            row_choices = [f"Ред {r['№']}: {r['_Проверка (Фактура -> Номенклатура)']}" for r in rows_data]
            sel_row_label = st.selectbox("1. Избери ред от фактурата:", row_choices, key=f"sel_row_{d_idx}")
            sel_row_idx = row_choices.index(sel_row_label)
        with c2:
            sel_nom_label = st.selectbox("2. Търси по име или Арт No:", nom_options, index=None, placeholder="Напиши част от име или номер...", key=f"sel_nom_{d_idx}")
        with c3:
            st.write("")
            st.write("")
            if st.button("Приложи и запомни", key=f"btn_learn_{d_idx}"):
                if sel_nom_label:
                    chosen_art, chosen_name = sel_nom_label.split(" - ", 1)
                    orig_inv_name = rows_data[sel_row_idx]["_Проверка (Фактура -> Номенклатура)"]
                    new_qty, new_p_no_vat = rows_data[sel_row_idx]["Kоличество"], rows_data[sel_row_idx]["Доставна цена без ДДС"]
                    chosen_art, chosen_name, new_qty, new_p_no_vat = apply_custom_unit_conversions(
                        orig_inv_name, chosen_art, chosen_name, new_qty, new_p_no_vat, nom_df
                    )
                    rows_data[sel_row_idx]["Артикул"] = chosen_name
                    rows_data[sel_row_idx]["Артикулен номер"] = chosen_art
                    rows_data[sel_row_idx]["Kоличество"] = new_qty
                    rows_data[sel_row_idx]["Доставна цена без ДДС"] = new_p_no_vat
                    rows_data[sel_row_idx]["Доставна цена с ДДС"] = round(new_p_no_vat * 1.2, 4) if new_p_no_vat > 0 else 0.0

                    clean_key = clean_invoice_item_name(orig_inv_name)
                    new_rule = f"- {clean_key} -> Арт № {chosen_art} ({chosen_name})"
                    if new_rule not in st.session_state["rules_text"]:
                        st.session_state["rules_text"] = st.session_state["rules_text"].rstrip() + "\n" + new_rule + "\n"
                        ok, msg = save_rules_to_github(st.session_state["rules_text"])
                        if ok:
                            st.success(f"Приложено и {msg}")
                        else:
                            st.warning(f"Приложено локално ({msg})")
                    st.rerun()

        df_view = pd.DataFrame(rows_data)
        table_height = (len(df_view) + 1) * 36 + 12
        edited_df = st.data_editor(
            df_view,
            hide_index=True,
            use_container_width=True,
            height=table_height,
            disabled=["№", "_Проверка (Фактура -> Номенклатура)"],
            key=f"editor_{d_idx}",
        )
        doc["rows"] = edited_df.to_dict(orient="records")

        export_df = build_export_df(doc["rows"])
        st.download_button(
            f"Изтегли import_{doc['invoice_number']}.xlsx",
            data=to_excel_bytes(export_df),
            file_name=f"import_{doc['invoice_number']}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dl_{d_idx}",
        )

        if "icash_client" in st.session_state:
            with st.expander(f"Изпрати Фактура {doc['invoice_number']} като ЧЕРНОВА в I-CASH", expanded=True):
                wh_list = st.session_state.get("icash_warehouses", [])
                reg_list = st.session_state.get("icash_registers", [])
                sup_list = st.session_state.get("icash_suppliers", [])

                wh_opts = [f"{w.get('id')} - {w.get('name')}" for w in wh_list]
                reg_opts = [f"{r.get('id')} - {r.get('name')}" for r in reg_list]
                sup_opts = [f"{s.get('name')} (ЕИК: {s.get('bulstat', '')})" for s in sup_list]

                def_sup_idx = find_best_supplier_index(sup_list, doc["supplier_name"], doc["supplier_eik"])
                ic1, ic2, ic3 = st.columns(3)
                with ic1:
                    sel_wh = st.selectbox("Обект / Склад", wh_opts, key=f"wh_{d_idx}")
                with ic2:
                    sel_reg = st.selectbox("Каса / Устройство", reg_opts, key=f"reg_{d_idx}")
                with ic3:
                    sel_sup = st.selectbox("Доставчик (автоматично или по избор)", sup_opts, index=def_sup_idx, key=f"sup_{d_idx}")

                if st.button(f"Запиши Фактура {doc['invoice_number']} като ЧЕРНОВА в I-CASH", key=f"send_{d_idx}"):
                    try:
                        wh_id = int(sel_wh.split(" - ")[0])
                        reg_id = int(sel_reg.split(" - ")[0])
                        sup_idx = sup_opts.index(sel_sup)
                        sup_id = int(sup_list[sup_idx]["id"])
                        res = st.session_state["icash_client"].create_delivery_draft(
                            export_df, warehouse_id=wh_id, cash_register_id=reg_id, supplier_id=sup_id, invoice_no=doc["invoice_number"]
                        )
                        st.success(f"Успешно създадена чернова в I-CASH! ID: {res.get('delivery_id')} | Вкарани редове: {res.get('added_count')}")
                        if res.get("skipped"):
                            st.warning(f"Пропуснати редове: {', '.join(res['skipped'])}")
                    except Exception as e:
                        st.error(f"Грешка при изпращане към I-CASH: {e}")

    if len(docs) > 1 and "icash_client" in st.session_state:
        st.markdown("---")
        if st.button(f"Запиши ВСИЧКИ {len(docs)} фактури като отделни ЧЕРНОВИ в I-CASH", type="primary"):
            wh_list = st.session_state.get("icash_warehouses", [])
            reg_list = st.session_state.get("icash_registers", [])
            sup_list = st.session_state.get("icash_suppliers", [])
            if wh_list and reg_list and sup_list:
                wh_id = int(wh_list[0]["id"])
                reg_id = int(reg_list[0]["id"])
                for d_idx, doc in enumerate(docs):
                    try:
                        sup_idx = find_best_supplier_index(sup_list, doc["supplier_name"], doc["supplier_eik"])
                        sup_id = int(sup_list[sup_idx]["id"])
                        exp_df = build_export_df(doc["rows"])
                        res = st.session_state["icash_client"].create_delivery_draft(
                            exp_df, warehouse_id=wh_id, cash_register_id=reg_id, supplier_id=sup_id, invoice_no=doc["invoice_number"]
                        )
                        st.success(f"Фактура {doc['invoice_number']}: Чернова ID {res.get('delivery_id')} ({res.get('added_count')} реда)")
                        if res.get("skipped"):
                            st.warning(f"Фактура {doc['invoice_number']} пропуснати: {', '.join(res['skipped'])}")
                    except Exception as e:
                        st.error(f"Грешка при Фактура {doc['invoice_number']}: {e}")
