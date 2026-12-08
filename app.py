import streamlit as st
import pandas as pd
import io
import os
import re
import json
import time
import base64
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from PIL import Image
from pydantic import BaseModel, Field
from typing import List, Optional
from google import genai
from google.genai import types
from icash_api import ICashClient

st.set_page_config(
    page_title="Автоматичен импорт на фактури към I-CASH",
    page_icon="🧾",
    layout="wide"
)

def get_secret(key: str, default: str = "") -> str:
    try:
        if key in st.secrets:
            return str(st.secrets[key]).strip()
    except Exception:
        pass
    return os.environ.get(key, default).strip()

GEMINI_API_KEY = get_secret("GEMINI_API_KEY")
ICASH_API_KEY = get_secret("ICASH_API_KEY")
ICASH_SECRET_KEY = get_secret("ICASH_SECRET_KEY")
ICASH_STOCK_ID = get_secret("ICASH_STOCK_ID", "20956")
ICASH_USER_ID = get_secret("ICASH_USER_ID", "2")
GITHUB_TOKEN = get_secret("GITHUB_TOKEN")
GITHUB_REPO = get_secret("GITHUB_REPO", "sa9026mm/fakturi-import")

RULES_FILE = "rules.txt"
NOMEN_FILE = "nomenklatura.xls"

class InvoiceRow(BaseModel):
    invoice_row_no: int = Field(description="Пореден номер на реда от колона N/№ на фактурата (1, 2, 3...)")
    raw_name: str = Field(description="Точното наименование на артикула от фактурата")
    raw_qty: float = Field(description="Количеството от колона Количество/Брой на фактурата")
    pieces_per_pack: int = Field(default=1, description="Брой единични бройки в стек/кашон САМО ако цената в колоната е за ЦЕЛИЯ стек/кашон. Ако цената е за 1 бройка, сложи 1!")
    unit_price_no_vat: float = Field(description="Единична цена БЕЗ ДДС за 1 единица (или 0.0 ако редът е бонус / с 100% отстъпка / сума 0.00)")
    net_line_total: float = Field(default=0.0, description="Крайна нетна стойност/сума на реда без ДДС от последната колона Стойност/Сума (0.0 ако е бонус)")
    is_bonus: bool = Field(default=False, description="True ако редът е подарък, бонус, 100% търговска отстъпка или стойността му е 0.00")

class InvoiceData(BaseModel):
    supplier_name: str = Field(description="Име на фирмата ДОСТАВЧИК (издател на фактурата, НИКОГА купувача СТЕО 17 ЕООД)")
    supplier_eik: str = Field(default="", description="ЕИК/БУЛСТАТ на доставчика (НИКОГА 205840843)")
    document_number: str = Field(default="", description="Номер на фактурата/стоковата разписка")
    document_date: str = Field(default="", description="Дата на документа във формат YYYY-MM-DD")
    rows: List[InvoiceRow]

class MatchedItem(BaseModel):
    invoice_row_no: int
    matched_code: Optional[str] = Field(default=None, description="Точният артикулен номер (код) от номенклатурата или None ако няма добро съвпадение")

class MatchResponse(BaseModel):
    matches: List[MatchedItem]

def load_rules() -> str:
    if os.path.exists(RULES_FILE):
        with open(RULES_FILE, "r", encoding="utf-8") as f:
            return f.read()
    return ""

def save_rules_local_and_github(new_rules_text: str) -> tuple[bool, str]:
    with open(RULES_FILE, "w", encoding="utf-8") as f:
        f.write(new_rules_text)
    if not GITHUB_TOKEN:
        return True, "Запазено локално (липсва GITHUB_TOKEN за постоянен запис)."
    try:
        api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{RULES_FILE}"
        headers = {
            "Authorization": f"token {GITHUB_TOKEN}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "Streamlit-Invoice-App"
        }
        sha = None
        try:
            req = urllib.request.Request(api_url, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                sha = data.get("sha")
        except Exception:
            pass

        payload = {
            "message": "Update rules.txt via Streamlit app",
            "content": base64.b64encode(new_rules_text.encode("utf-8")).decode("utf-8")
        }
        if sha:
            payload["sha"] = sha

        req_put = urllib.request.Request(
            api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="PUT"
        )
        with urllib.request.urlopen(req_put, timeout=15) as resp_put:
            if resp_put.status in (200, 201):
                return True, "Запазено завинаги в GitHub!"
            return False, f"GitHub върна статус {resp_put.status}"
    except Exception as e:
        return False, f"Грешка при запис в GitHub: {e}"

@st.cache_data(show_spinner=False)
def load_nomenclature_from_bytes(file_bytes: bytes, filename: str) -> pd.DataFrame:
    if filename.lower().endswith(".csv"):
        try:
            df = pd.read_csv(io.BytesIO(file_bytes), sep=None, engine="python")
        except Exception:
            df = pd.read_csv(io.BytesIO(file_bytes), encoding="cp1251", sep=None, engine="python")
    else:
        try:
            df = pd.read_excel(io.BytesIO(file_bytes))
        except Exception:
            tables = pd.read_html(io.BytesIO(file_bytes))
            df = tables[0]

    df.columns = [str(c).strip() for c in df.columns]
    code_col = None
    name_col = None
    for c in df.columns:
        cl = c.lower()
        if any(k in cl for k in ["код", "арт", "номер", "code", "id", "№"]):
            if code_col is None:
                code_col = c
        if any(k in cl for k in ["име", "наименование", "артикул", "стока", "name", "product"]):
            if name_col is None:
                name_col = c

    if code_col is None:
        code_col = df.columns[0]
    if name_col is None:
        name_col = df.columns[1] if len(df.columns) > 1 else df.columns[0]

    clean_df = pd.DataFrame()
    clean_df["code"] = df[code_col].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    clean_df["name"] = df[name_col].astype(str).str.strip()
    clean_df = clean_df[
        (clean_df["code"] != "") &
        (clean_df["code"].str.lower() != "nan") &
        (clean_df["name"] != "") &
        (clean_df["name"].str.lower() != "nan")
    ].drop_duplicates(subset=["code"]).reset_index(drop=True)
    return clean_df

def get_nomenclature_df(uploaded_nomen) -> pd.DataFrame:
    if uploaded_nomen is not None:
        return load_nomenclature_from_bytes(uploaded_nomen.getvalue(), uploaded_nomen.name)
    for fname in ["nomenklatura.xls", "nomenklatura.xlsx", "nomenklatura.csv"]:
        if os.path.exists(fname):
            with open(fname, "rb") as f:
                return load_nomenclature_from_bytes(f.read(), fname)
    return pd.DataFrame(columns=["code", "name"])

def clean_raw_name_for_search(name: str) -> str:
    s = str(name).strip()
    s = re.sub(r"^0\d{4,6}\s+", "", s)
    s = re.sub(r"/\s*(?:x|х|\*)?\s*\d+\s*(?:бр\.?|k|к)?\s*/?", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\(\s*\d+\s*/\s*[kк]\s*\)", " ", s, flags=re.IGNORECASE)
    replacements = [
        (r"\bВА\s+Б\.", "Бисквити "),
        (r"\bВ-ЛА\b", "Вафла"),
        (r"\bВ\.НАЯ\b", "Вафла Ная"),
        (r"\bБ-С\b", "Бонбони"),
        (r"\bТЕЧ\.ШОКОЛАД\b", "Течен шоколад"),
        (r"\bКЪМ\.\b", "Шоколад"),
        (r"\bШ-Д\b", "Шоколад"),
        (r"\bБ-ТИ\b", "Бисквити"),
        (r"\bБ-КИ\b", "Бисквити"),
        (r"\bКР-Н\b", "Кроасан"),
        (r"\bВАФ\.\b", "Вафла"),
        (r"\bХЕЛЛ\b", "Хел Hell"),
        (r"\bКСИКСО\b", "Хихо Xixo"),
        (r"\bАЙС КОФИ\b", "Хел Кафе Ice Coffee"),
        (r"\bМОНСТЪР\b", "Monster Монстър"),
        (r"\bФЮЗТИЙ\b", "Fuzetea Фюзтий"),
        (r"\bЛОТО\b", "Lotto Лото"),
        (r"\bЧИЗИ\b", "Chizi Cheezy Чизи"),
        (r"\bЮЛКЕР\b", "Ulker Юлкер"),
        (r"\bЧИО\b", "Chio Чио"),
    ]
    for pat, rep in replacements:
        s = re.sub(pat, rep, s, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", s).strip()

def get_gemini_client() -> genai.Client:
    return genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(api_version="v1alpha")
    )

def prepare_image_part(file_bytes: bytes, mime_type: str) -> types.Part:
    if mime_type == "application/pdf":
        return types.Part.from_bytes(data=file_bytes, mime_type="application/pdf")
    img = Image.open(io.BytesIO(file_bytes))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    max_dim = 1450
    if max(img.size) > max_dim:
        ratio = max_dim / float(max(img.size))
        new_size = (int(img.size[0] * ratio), int(img.size[1] * ratio))
        img = img.resize(new_size, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")

def call_gemini_structured(contents, schema_cls, prefer_lite: bool = True):
    client = get_gemini_client()
    models = ["gemini-3.1-flash-lite", "gemini-3-flash-preview"] if prefer_lite else ["gemini-3-flash-preview", "gemini-3.1-flash-lite"]
    last_err = None
    for model_name in models:
        for attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema_cls,
                        temperature=0.05
                    )
                )
                return json.loads(resp.text), model_name
            except Exception as e:
                last_err = e
                err_str = str(e)
                if "429" in err_str or "503" in err_str or "504" in err_str or "DEADLINE" in err_str:
                    time.sleep(2.5 * (attempt + 1))
                    continue
                break
    raise RuntimeError(f"Грешка от Gemini API: {last_err}")

def apply_business_rules_to_row(row: dict, code_to_name: dict) -> dict:
    raw_name = str(row.get("raw_name", "")).strip()
    raw_low = raw_name.lower()
    qty = float(row.get("raw_qty", 0.0))
    pieces = int(row.get("pieces_per_pack", 1) or 1)
    unit_price = float(row.get("unit_price_no_vat", 0.0))
    line_total = float(row.get("net_line_total", 0.0))
    is_bonus = bool(row.get("is_bonus", False))
    matched_code = row.get("matched_code")

    # 1. Защита срещу грешно умножаване по 10 при (10/k) на Чио Чипс / Яско Комерс
    if re.search(r"\(\s*10\s*/\s*[kк]\s*\)", raw_low):
        if pieces == 10 and qty >= 20 and qty % 10 == 0:
            qty = qty / 10.0
        pieces = 1

    # 2. Ако pieces_per_pack > 1 (стек/кашон) И цената на реда е за ЦЕЛИЯ стек, преизчисляваме към 1 бройка
    if pieces > 1:
        # Проверяваме дали unit_price вече е за 1 брой или е за целия стек
        if line_total > 0 and qty > 0:
            calc_total_if_pack_price = qty * unit_price
            calc_total_if_unit_price = qty * pieces * unit_price
            if abs(calc_total_if_pack_price - line_total) <= max(0.05, line_total * 0.02):
                # Цената е за целия стек -> умножаваме бройките и делим цената на pieces
                qty = qty * pieces
                unit_price = round(unit_price / pieces, 4)
            elif abs(calc_total_if_unit_price - line_total) <= max(0.05, line_total * 0.02):
                # Цената вече е за 1 бройка, само умножаваме бройките по pieces
                qty = qty * pieces
        else:
            qty = qty * pieces
            if unit_price > 0:
                unit_price = round(unit_price / pieces, 4)

    # 3. Проверка на бонус / 100% отстъпка -> строго 0.0
    if is_bonus or (line_total == 0.0 and "отстъп" in raw_low) or (line_total == 0.0 and unit_price == 0.0):
        unit_price = 0.0

    # 4. Математическа самопроверка Стойност / Ед. цена = Точно количество (ако не е бонус и няма специална разфасовка)
    if not is_bonus and line_total > 0 and unit_price > 0:
        expected_qty = line_total / unit_price
        if abs(expected_qty - round(expected_qty)) < 0.03 and abs(round(expected_qty) - qty) >= 1:
            qty = float(round(expected_qty))

    # 5. Специални правила за разфасовки на клиента:
    # - Кафе Бианчи 1кг -> 140 бр. от код 1
    if ("бианчи" in raw_low or "bianchi" in raw_low) and ("1кг" in raw_low or "1 кг" in raw_low or "1kg" in raw_low or "1000" in raw_low):
        matched_code = "1"
        if qty < 50:
            unit_price = round(unit_price / 140.0, 4) if unit_price > 0 else 0.0
            qty = qty * 140.0

    # - Мляко 1л / Mizo barista 1л -> 20 бр. от код 4
    elif ("мляко" in raw_low or "mizo" in raw_low or "мизо" in raw_low or "barista" in raw_low) and ("1л" in raw_low or "1 л" in raw_low or "1l" in raw_low or "1.0" in raw_low):
        matched_code = "4"
        if qty < 100:
            unit_price = round(unit_price / 20.0, 4) if unit_price > 0 else 0.0
            qty = qty * 20.0

    # - Кафе Лаваца дози 100 бр. -> x 100
    elif ("лаваца" in raw_low or "lavazza" in raw_low) and ("дози" in raw_low or "100" in raw_low):
        if qty < 50:
            unit_price = round(unit_price / 100.0, 4) if unit_price > 0 else 0.0
            qty = qty * 100.0

    # - Мед 30 бр. -> x 30
    elif "мед" in raw_low and ("30" in raw_low or "15 гр" in raw_low or "15гр" in raw_low):
        if qty < 25:
            unit_price = round(unit_price / 30.0, 4) if unit_price > 0 else 0.0
            qty = qty * 30.0

    # - Сметана айриш 10 бр. -> x 10
    elif ("сметана" in raw_low or "айриш" in raw_low or "irish" in raw_low) and ("10" in raw_low or "14гр" in raw_low or "14 гр" in raw_low):
        if qty <= 30:
            unit_price = round(unit_price / 10.0, 4) if unit_price > 0 else 0.0
            qty = qty * 10.0

    matched_name = code_to_name.get(str(matched_code), "") if matched_code else ""
    return {
        "invoice_row_no": int(row.get("invoice_row_no", 1)),
        "matched_name": matched_name,
        "matched_code": str(matched_code) if matched_code else None,
        "qty": round(qty, 3),
        "unit_price": round(unit_price, 4),
        "raw_name": raw_name
    }

def process_single_invoice(idx: int, file_name: str, file_bytes: bytes, mime_type: str, nomen_text: str, code_to_name: dict, custom_rules: str) -> dict:
    img_part = prepare_image_part(file_bytes, mime_type)

    extract_prompt = f"""Ти си експерт счетоводител. Разчети ВСИЧКИ редове от тази фактура / стокова разписка от ред 1 до последния ред преди общата сума.
КРИТИЧНИ ПРАВИЛА ПРИ РАЗЧИТАНЕ:
1. ДОСТАВЧИК: Извлечи името и ЕИК на фирмата ИЗДАТЕЛ (доставчик). НИКОГА не взимай купувача "СТЕО 17 ЕООД" или ЕИК "205840843"!
2. ПЪЛНОТА БЕЗ СЛИВАНЕ: Извлечи ВСЕКИ номериран ред поред (1, 2, 3... до края). Ако два реда имат сходно име (напр. един и същ чипс на два реда или различни вкусове Лоакер), ги извлечи като ОТДЕЛНИ редове!
3. БОНУС РЕДОВЕ И 100% ОТСТЪПКА:
   - Ако на реда пише 100% отстъпка, Арт. отст % = 100.00, Стойност = 0.00 или под артикула има ред "100% Търг. Отстъпка" с отрицателна сума, равна на стойността на реда: задай is_bonus = true, unit_price_no_vat = 0.0 и net_line_total = 0.0! НЕ създавай отделен ред за самата отстъпка.
4. СТЕКОВЕ И КАШОНИ:
   - При записи като "(10/k)" на Яско Комерс (където в колона Количество пише 2 или 10, а ед. цена е 1.2470), това е бройка, НЕ стек -> сложи pieces_per_pack = 1!
   - При записи като "/X 6/", "/X 12/", "/X 24/", "X 12" (като Кока-Кола ХБК или Михайлови), където в колона Количество пише брой стекове (напр. 1, 2, 3), а цената в колоната е за ЦЕЛИЯ стек: сложи pieces_per_pack = 6 / 12 / 24 (броя в стека)!
   - Ако в колона Количество вече е написано общото количество в бройки (напр. 18, 24, 36) и цената е за 1 бройка: сложи pieces_per_pack = 1!
5. ПРОВЕРКА ПО КОЛОНИ: Внимавай при таблици с междинни колони (Партида, Срок на годност) — не размествай количествата между съседни редове! Винаги попълвай net_line_total от колона Стойност/Сума без ДДС."""

    extracted, model_used = call_gemini_structured([img_part, extract_prompt], InvoiceData, prefer_lite=True)

    rows_for_matching = []
    for r in extracted.get("rows", []):
        cleaned = clean_raw_name_for_search(r.get("raw_name", ""))
        rows_for_matching.append({
            "invoice_row_no": r.get("invoice_row_no"),
            "raw_name": r.get("raw_name"),
            "cleaned_name": cleaned
        })

    match_prompt = f"""Свържи всеки артикул от фактурата с най-точния артикулен номер (matched_code) от НОМЕНКЛАТУРАТА по-долу.

СПЕЦИАЛНИ ПРАВИЛА НА ПОТРЕБИТЕЛЯ (С НАЙ-ВИСОК ПРИОРИТЕТ):
{custom_rules}

ВАЖНИ ПРАВИЛА ЗА СВЪРЗВАНЕ:
1. Транслитерирай между кирилица и латиница (напр. ЧИО = Chio, ЛОТО = Lotto, ХЕЛЛ = Хел, КСИКСО = Хихо, ЧИЗИ = Chizi/Cheezy, МОНСТЪР = Monster, ФЮЗТИЙ = Fuzetea).
2. Спазвай точния грамаж и обем (напр. 500мл / 0.5л не е 700мл или 200мл; 120гр е 120гр; 250мл не е 500мл).
3. НИКОГА не свързвай чиста водка с овкусена водка, нито солени бисквити с шоколад, нито храни със списания/цигари.
4. Ако наистина няма подходящ артикул в номенклатурата, върни null.

АРТИКУЛИ ОТ ФАКТУРАТА:
{json.dumps(rows_for_matching, ensure_ascii=False)}

ПЪЛНА НОМЕНКЛАТУРА (Код: Име):
{nomen_text}"""

    matched_res, _ = call_gemini_structured([match_prompt], MatchResponse, prefer_lite=True)
    match_map = {m["invoice_row_no"]: m.get("matched_code") for m in matched_res.get("matches", [])}

    final_rows = []
    for r in extracted.get("rows", []):
        r_no = r.get("invoice_row_no")
        r["matched_code"] = match_map.get(r_no)
        processed_r = apply_business_rules_to_row(r, code_to_name)
        final_rows.append(processed_r)

    return {
        "idx": idx,
        "file_name": file_name,
        "supplier_name": extracted.get("supplier_name", ""),
        "supplier_eik": extracted.get("supplier_eik", ""),
        "document_number": extracted.get("document_number", ""),
        "document_date": extracted.get("document_date", ""),
        "model_used": model_used,
        "rows": final_rows
    }

def build_icash_excel(rows: list) -> bytes:
    records = []
    for r in rows:
        code = str(r.get("Артикулен номер") or "").strip()
        if not code or code == "None":
            continue
        records.append({
            "Артикулен номер": code,
            "Артикул": r.get("Артикул", ""),
            "Количество": float(r.get("Количество", 0)),
            "Доставна цена без ДДС": float(r.get("Доставна цена без ДДС", 0)),
            "Отстъпка %": 0,
            "ДДС %": 20,
            "Партида": "",
            "Срок на годност": "",
            "Сериен номер": "",
            "Местоположение": "",
            "Баркод": "",
            "Забележка": r.get("_Проверка", "")
        })
    df_out = pd.DataFrame(records)
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df_out.to_excel(writer, index=False, sheet_name="Import")
    return buf.getvalue()

def match_supplier_in_icash(partners: list, supplier_name: str, supplier_eik: str) -> int:
    if not partners:
        return 0
    eik_clean = re.sub(r"\D", "", str(supplier_eik or ""))
    if eik_clean and eik_clean != "205840843":
        for idx, p in enumerate(partners):
            p_eik = re.sub(r"\D", "", str(p.get("eik") or p.get("bulstat") or p.get("vat_number") or ""))
            if p_eik and p_eik == eik_clean:
                return idx
    sup_tokens = set(re.findall(r"[а-яa-z0-9]{3,}", str(supplier_name or "").lower())) - {"еоод", "оод", "еад", "ад", "ет", "фирма"}
    best_idx = 0
    best_score = 0
    for idx, p in enumerate(partners):
        p_name = str(p.get("name") or p.get("company_name") or "").lower()
        p_tokens = set(re.findall(r"[а-яa-z0-9]{3,}", p_name)) - {"еоод", "оод", "еад", "ад", "ет"}
        score = len(sup_tokens & p_tokens)
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx

def send_invoice_to_icash(client: ICashClient, partner_id, doc_no: str, doc_date: str, rows: list) -> tuple[bool, str]:
    items = []
    skipped = 0
    for r in rows:
        code = str(r.get("Артикулен номер") or "").strip()
        qty = float(r.get("Количество") or 0)
        price = float(r.get("Доставна цена без ДДС") or 0)
        if not code or code == "None" or qty <= 0:
            skipped += 1
            continue
        if price <= 0:
            price = 0.0001
        items.append({
            "code": code,
            "qty": qty,
            "price": price
        })
    if not items:
        return False, "Няма валидни редове с попълнен артикулен номер."
    try:
        res = client.create_delivery_draft(
            partner_id=partner_id,
            doc_number=doc_no,
            doc_date=doc_date,
            items=items
        )
        msg = f"Успешно създадена чернова в I-CASH ({len(items)} артикула)!"
        if isinstance(res, dict) and res.get("id"):
            msg = f"Успешно създадена чернова № {res.get('id')} в I-CASH ({len(items)} артикула)!"
        if skipped:
            msg += f" (Пропуснати празни редове: {skipped})"
        return True, msg
    except Exception as e:
        return False, f"Грешка при запис в I-CASH: {e}"

# ================= SIDEBAR =================
with st.sidebar:
    st.header("⚙️ Настройки")

    st.subheader("1. Номенклатура")
    uploaded_nomen = st.file_uploader("Качи нов XLS/XLSX/CSV (по желание)", type=["xls", "xlsx", "csv"], key="nomen_up")
    nomen_df = get_nomenclature_df(uploaded_nomen)
    if not nomen_df.empty:
        st.success(f"Заредени {len(nomen_df)} артикула от номенклатурата.")
    else:
        st.error("Липсва номенклатура!")

    st.subheader("2. Специални правила (Памет)")
    if "rules_text" not in st.session_state:
        st.session_state["rules_text"] = load_rules()

    rules_input = st.text_area(
        "Правила за разпознаване:",
        value=st.session_state["rules_text"],
        height=170,
        key="rules_area"
    )
    if st.button("💾 Запази правилата завинаги", use_container_width=True):
        st.session_state["rules_text"] = rules_input
        ok, msg = save_rules_local_and_github(rules_input)
        if ok:
            st.success(msg)
        else:
            st.error(msg)

    st.subheader("3. Връзка с I-CASH")
    if "icash_client" not in st.session_state:
        st.session_state["icash_client"] = None
    if "icash_partners" not in st.session_state:
        st.session_state["icash_partners"] = []

    if st.button("🔌 Свържи се с I-CASH", use_container_width=True):
        if not ICASH_API_KEY or not ICASH_SECRET_KEY:
            st.error("Липсват ICASH_API_KEY или ICASH_SECRET_KEY в Secrets!")
        else:
            try:
                client = ICashClient(
                    api_key=ICASH_API_KEY,
                    secret_key=ICASH_SECRET_KEY,
                    warehouse_id=ICASH_STOCK_ID,
                    user_id=ICASH_USER_ID
                )
                partners = client.fetch_partners()
                st.session_state["icash_client"] = client
                st.session_state["icash_partners"] = partners or []
                st.success(f"Успешна връзка с I-CASH! ({len(st.session_state['icash_partners'])} доставчика)")
            except Exception as e:
                st.error(f"Грешка при вход в I-CASH: {e}")

    if st.session_state["icash_client"] is not None:
        st.info(f"🟢 Свързан с I-CASH (Склад: {ICASH_STOCK_ID})")

# ================= MAIN UI =================
st.title("🧾 Автоматичен импорт на фактури към I-CASH")

uploaded_files = st.file_uploader(
    "Качи една или няколко снимки / PDF на фактури:",
    type=["png", "jpg", "jpeg", "webp", "pdf"],
    accept_multiple_files=True
)

if "processed_docs" not in st.session_state:
    st.session_state["processed_docs"] = []

if uploaded_files and st.button("🚀 Генерирай файлове за импорт", type="primary"):
    if not GEMINI_API_KEY:
        st.error("Липсва GEMINI_API_KEY в Secrets!")
    elif nomen_df.empty:
        st.error("Моля, заредете номенклатура в лявото меню!")
    else:
        code_to_name = dict(zip(nomen_df["code"], nomen_df["name"]))
        nomen_lines = [f"{row.code}: {row.name}" for row in nomen_df.itertuples(index=False)]
        nomen_text = "\n".join(nomen_lines)
        current_rules = st.session_state.get("rules_text", "")

        progress_bar = st.progress(0, text="Започва паралелна обработка на документите...")
        total_files = len(uploaded_files)
        results_by_idx = {}
        errors = []

        with ThreadPoolExecutor(max_workers=min(5, total_files)) as executor:
            futures = {}
            for i, f in enumerate(uploaded_files):
                fut = executor.submit(
                    process_single_invoice,
                    i,
                    f.name,
                    f.getvalue(),
                    f.type or "image/jpeg",
                    nomen_text,
                    code_to_name,
                    current_rules
                )
                futures[fut] = (i, f.name)

            done_count = 0
            for fut in as_completed(futures):
                i, fname = futures[fut]
                done_count += 1
                try:
                    results_by_idx[i] = fut.result()
                except Exception as e:
                    errors.append(f"❌ {fname}: {e}")
                progress_bar.progress(
                    done_count / total_files,
                    text=f"Обработени {done_count} от {total_files} документа..."
                )

        progress_bar.empty()
        for err in errors:
            st.error(err)

        st.session_state["processed_docs"] = [results_by_idx[i] for i in sorted(results_by_idx.keys())]

docs = st.session_state.get("processed_docs", [])
if docs:
    code_to_name = dict(zip(nomen_df["code"], nomen_df["name"]))
    nomen_options = [""] + [f"{r.code} | {r.name}" for r in nomen_df.itertuples(index=False)]
    partners = st.session_state.get("icash_partners", [])
    partner_labels = [f"{p.get('name') or p.get('company_name', 'Неизвестен')} (ЕИК: {p.get('eik') or p.get('bulstat', '-')})" for p in partners]

    for doc_i, doc in enumerate(docs):
        st.markdown("---")
        st.subheader(f"📄 Документ {doc_i + 1}/{len(docs)}: {doc['file_name']}")
        st.caption(
            f"Доставчик: **{doc['supplier_name']}** | ЕИК: `{doc['supplier_eik']}` | "
            f"Документ №: `{doc['document_number']}` | Дата: `{doc['document_date']}` | Модел: `{doc['model_used']}`"
        )

        # Бързо обучение над таблицата
        with st.expander("🎓 Бързо обучение: свържи артикул от фактурата завинаги"):
            col_q1, col_q2, col_q3 = st.columns([2, 2, 1])
            raw_choices = [r["raw_name"] for r in doc["rows"]]
            sel_raw = col_q1.selectbox("Текст от фактурата:", raw_choices, key=f"sel_raw_{doc_i}")
            sel_nom = col_q2.selectbox("Отговаря на артикул от номенклатурата:", nomen_options, key=f"sel_nom_{doc_i}")
            if col_q3.button("✅ Приложи и запомни", key=f"learn_btn_{doc_i}", use_container_width=True):
                if sel_raw and sel_nom:
                    chosen_code = sel_nom.split(" | ")[0].strip()
                    chosen_name = code_to_name.get(chosen_code, "")
                    new_rule_line = f"- {sel_raw} -> Арт № {chosen_code} ({chosen_name})"
                    updated_rules = (st.session_state.get("rules_text", "").strip() + "\n" + new_rule_line).strip()
                    st.session_state["rules_text"] = updated_rules
                    save_rules_local_and_github(updated_rules)

                    for r in doc["rows"]:
                        if r["raw_name"] == sel_raw:
                            r["matched_code"] = chosen_code
                            r["matched_name"] = chosen_name
                            updated_r = apply_business_rules_to_row({
                                "invoice_row_no": r["invoice_row_no"],
                                "raw_name": r["raw_name"],
                                "raw_qty": r["qty"],
                                "pieces_per_pack": 1,
                                "unit_price_no_vat": r["unit_price"],
                                "net_line_total": 0.0,
                                "is_bonus": r["unit_price"] == 0,
                                "matched_code": chosen_code
                            }, code_to_name)
                            r.update(updated_r)
                    st.rerun()

        table_data = []
        for idx_r, r in enumerate(doc["rows"], start=1):
            table_data.append({
                "№": idx_r,
                "Артикул": r.get("matched_name", ""),
                "Артикулен номер": r.get("matched_code") or "",
                "Количество": float(r.get("qty", 0)),
                "Доставна цена без ДДС": float(r.get("unit_price", 0)),
                "_Проверка": r.get("raw_name", "")
            })

        df_table = pd.DataFrame(table_data)
        row_height = 35
        table_height = max(140, (len(df_table) + 1) * row_height + 12)

        edited_df = st.data_editor(
            df_table,
            key=f"editor_{doc_i}",
            hide_index=True,
            use_container_width=True,
            height=table_height,
            column_config={
                "№": st.column_config.NumberColumn("№", disabled=True, width="small"),
                "Артикул": st.column_config.TextColumn("Артикул", width="large"),
                "Артикулен номер": st.column_config.TextColumn("Артикулен номер", width="small"),
                "Количество": st.column_config.NumberColumn("Количество", format="%.3f", width="small"),
                "Доставна цена без ДДС": st.column_config.NumberColumn("Доставна цена без ДДС", format="%.4f", width="small"),
                "_Проверка": st.column_config.TextColumn("_Проверка", disabled=True, width="large")
            }
        )

        # Синхронизираме името на артикула, ако потребителят е въвел ръчно нов код в таблицата
        final_rows_for_doc = []
        for _, er in edited_df.iterrows():
            c_str = str(er["Артикулен номер"]).strip()
            a_str = str(er["Артикул"]).strip()
            if c_str in code_to_name and (not a_str or a_str == "None"):
                a_str = code_to_name[c_str]
            final_rows_for_doc.append({
                "№": er["№"],
                "Артикул": a_str,
                "Артикулен номер": c_str,
                "Количество": float(er["Количество"]),
                "Доставна цена без ДДС": float(er["Доставна цена без ДДС"]),
                "_Проверка": er["_Проверка"]
            })
        doc["edited_rows"] = final_rows_for_doc

        c_dl, c_sup, c_send = st.columns([1.2, 2.2, 1.6])
        excel_bytes = build_icash_excel(final_rows_for_doc)
        dl_name = f"{doc['document_number'] or f'faktura_{doc_i+1}'}.xlsx"
        c_dl.download_button(
            label=f"📥 Изтегли Excel ({doc['document_number'] or doc_i+1})",
            data=excel_bytes,
            file_name=dl_name,
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dl_btn_{doc_i}",
            use_container_width=True
        )

        if st.session_state["icash_client"] is not None and partner_labels:
            def_idx = match_supplier_in_icash(partners, doc["supplier_name"], doc["supplier_eik"])
            sel_partner_label = c_sup.selectbox(
                "Доставчик в I-CASH:",
                partner_labels,
                index=def_idx,
                key=f"partner_sel_{doc_i}",
                label_visibility="collapsed"
            )
            sel_partner_idx = partner_labels.index(sel_partner_label)
            doc["selected_partner_id"] = partners[sel_partner_idx].get("id")

            if c_send.button("📤 Запиши ЧЕРНОВА в I-CASH", key=f"send_one_{doc_i}", use_container_width=True):
                ok, msg = send_invoice_to_icash(
                    st.session_state["icash_client"],
                    doc["selected_partner_id"],
                    doc["document_number"],
                    doc["document_date"],
                    final_rows_for_doc
                )
                if ok:
                    st.success(msg)
                else:
                    st.error(msg)

    # Масово записване на всички чернови наведнъж
    if len(docs) >= 2 and st.session_state["icash_client"] is not None and partner_labels:
        st.markdown("---")
        if st.button(
            f"🚀 Запиши ВСИЧКИ {len(docs)} фактури като отделни ЧЕРНОВИ в I-CASH",
            type="primary",
            use_container_width=True
        ):
            for doc_i, doc in enumerate(docs):
                p_id = doc.get("selected_partner_id")
                if p_id is None:
                    def_idx = match_supplier_in_icash(partners, doc["supplier_name"], doc["supplier_eik"])
                    p_id = partners[def_idx].get("id")
                ok, msg = send_invoice_to_icash(
                    st.session_state["icash_client"],
                    p_id,
                    doc["document_number"],
                    doc["document_date"],
                    doc.get("edited_rows", [])
                )
                if ok:
                    st.success(f"Документ {doc_i+1} ({doc['document_number'] or doc['file_name']}): {msg}")
                else:
                    st.error(f"Документ {doc_i+1} ({doc['document_number'] or doc['file_name']}): {msg}")
