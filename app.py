import streamlit as st
import pandas as pd
import io
import os
import re
import time
import json
import base64
import urllib.request
import urllib.error
from typing import List, Optional
from pydantic import BaseModel, Field
from google import genai
from google.genai import types
from PIL import Image

try:
    from icash_api import ICashClient
except ImportError:
    ICashClient = None

st.set_page_config(page_title="Автоматичен импорт на фактури", layout="wide")

# ==========================================
# 1. НАСТРОЙКИ И API КЛЮЧОВЕ (SECRETS)
# ==========================================
def get_secret(key: str, default: str = "") -> str:
    try:
        if key in st.secrets:
            return str(st.secrets[key]).strip()
    except Exception:
        pass
    return os.environ.get(key, default).strip()

GEMINI_API_KEY = get_secret("GEMINI_API_KEY")
ICASH_API_URL = get_secret("ICASH_API_URL", "https://v4.icash.bg/clientapi/v1")
ICASH_API_KEY = get_secret("ICASH_API_KEY")
ICASH_SECRET_KEY = get_secret("ICASH_SECRET_KEY")
ICASH_STOCK_ID = get_secret("ICASH_STOCK_ID", "20956")
ICASH_USER_ID = get_secret("ICASH_USER_ID", "2")
GITHUB_TOKEN = get_secret("GITHUB_TOKEN")
GITHUB_REPO = get_secret("GITHUB_REPO", "sa9026mm/fakturi-import")

RULES_FILE = "rules.txt"
NOMEN_FILE = "nomenklatura.xls"

# ==========================================
# 2. УПРАВЛЕНИЕ НА ПАМЕТТА (GITHUB + ЛОКАЛНО)
# ==========================================
def load_rules() -> str:
    if os.path.exists(RULES_FILE):
        try:
            with open(RULES_FILE, "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            pass
    return (
        "- Всички разфасовки 3л на Шато Карнобат влизат под Арт № 10.\n"
        "- Всички сортове Вино Сайкъл 750мл влизат под Арт № 18.\n"
        "- Трапезна вода Сердика липсва в номенклатурата -> остави Арт № празен.\n"
    )

def save_rules_everywhere(new_rules_text: str) -> tuple[bool, str]:
    try:
        with open(RULES_FILE, "w", encoding="utf-8") as f:
            f.write(new_rules_text)
    except Exception as e:
        return False, f"Грешка при локален запис: {e}"

    if not GITHUB_TOKEN:
        return True, "Запазено локално (добавете GITHUB_TOKEN в Secrets за постоянен запис)."

    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{RULES_FILE}"
    headers = {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "Streamlit-Fakturi-App"
    }

    sha = None
    try:
        req = urllib.request.Request(api_url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            sha = data.get("sha")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return False, f"GitHub грешка при четене ({e.code}): {e.reason}"
    except Exception as e:
        return False, f"Мрежова грешка към GitHub: {e}"

    payload = {
        "message": "Автоматично обновяване на rules.txt от приложението",
        "content": base64.b64encode(new_rules_text.encode("utf-8")).decode("utf-8"),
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
            return False, f"GitHub върна статус {resp.status}"
    except Exception as e:
        return False, f"Грешка при запис в GitHub: {e}"

# ==========================================
# 3. НОРМАЛИЗАЦИЯ, ПРЕФИКСИ И ТРАНСЛИТЕРАЦИЯ
# ==========================================
TRANSLIT_MAP = {
    "монстър": "monster",
    "фюзтий": "fuzetea",
    "хихо": "xixo",
    "ксиксо": "xixo",
    "хелл": "hell",
    "хел": "hell",
    "айс кофи": "ice coffee",
    "чио": "chio",
    "лейс": "lays",
    "лото": "lotto",
    "чизи": "chizi cheezy",
    "юлкер": "ulker",
    "ловаца": "lavazza",
    "лаваца": "lavazza",
    "мизо": "mizo",
    "бариста": "barista",
    "фит спо": "fit spo",
    "фитспо": "fitspo",
    "лоакер": "loacker",
    "милка": "milka",
    "орео": "oreo",
    "тук": "tuc",
    "барни": "barni",
    "севън дейс": "7 days",
    "бейк ролс": "bake rolls",
    "пепси": "pepsi",
    "миринда": "mirinda",
    "кока кола": "coca cola",
    "фанта": "fanta",
    "спрайт": "sprite",
    "швепс": "schweppes",
    "девин": "devin",
    "банкя": "bankya",
    "горна баня": "gorna banya",
    "велинград": "velingrad",
    "пирин": "pirin",
    "загорка": "zagorka",
    "каменица": "kamenitza",
    "шуменско": "shumensko",
    "пиринско": "pirinsko",
    "ариана": "ariana",
    "хайнекен": "heineken",
    "старопрамен": "staropramen",
    "ббб": "bbb",
}

def clean_supplier_prefix_suffix(text: str) -> str:
    s = str(text).strip()
    s = re.sub(r"^\d{5,8}\s+", "", s)
    s = re.sub(r"/\s*[xхXХ]?\s*\d+\s*(бр\.?|бф)?\s*/?$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bВ-ЛА\b", "Вафла", s, flags=re.IGNORECASE)
    s = re.sub(r"\bВ\.НАЯ\b", "Вафла Ная", s, flags=re.IGNORECASE)
    s = re.sub(r"\bВА\s+Б\.ЕМИ\b", "Еми", s, flags=re.IGNORECASE)
    s = re.sub(r"\bВА\s+Б\.ЛОКУМКИ\b", "Локумки", s, flags=re.IGNORECASE)
    s = re.sub(r"\bТЕЧ\.ШОКОЛАД\b", "Течен шоколад", s, flags=re.IGNORECASE)
    s = re.sub(r"\bБ-С\b", "Бисквити", s, flags=re.IGNORECASE)
    return s.strip()

def normalize_text(text: str) -> str:
    s = clean_supplier_prefix_suffix(text).lower()
    for bg, en in TRANSLIT_MAP.items():
        if bg in s:
            s = f"{s} {en}"
    s = re.sub(r"0[.,]500\s*л?\b|0[.,]5\s*л\b", "500мл 0.5л", s)
    s = re.sub(r"0[.,]750\s*л?\b|0[.,]75\s*л\b", "750мл 0.75л", s)
    s = re.sub(r"0[.,]700\s*л?\b|0[.,]7\s*л\b", "700мл 0.7л", s)
    s = re.sub(r"0[.,]330\s*л?\b|0[.,]33\s*л\b", "330мл 0.33л", s)
    s = re.sub(r"0[.,]250\s*л?\b|0[.,]25\s*л\b", "250мл 0.25л", s)
    s = re.sub(r"1[.,]500\s*л?\b|1[.,]5\s*л\b", "1500мл 1.5л", s)
    s = re.sub(r"1[.,]250\s*л?\b|1[.,]25\s*л\b", "1250мл 1.25л", s)
    s = re.sub(r"2[.,]000\s*л?\b|2[.,]00\s*л\b|2[.,]0\s*л\b", "2000мл 2л", s)
    return s

# ==========================================
# 4. ЗАРЕЖДАНЕ НА НОМЕНКЛАТУРА
# ==========================================
@st.cache_data(show_spinner=False)
def load_nomenclature(file_bytes: Optional[bytes] = None, filename: str = NOMEN_FILE) -> pd.DataFrame:
    df = None
    try:
        if file_bytes is not None:
            if filename.lower().endswith(".csv"):
                df = pd.read_csv(io.BytesIO(file_bytes))
            else:
                try:
                    df = pd.read_excel(io.BytesIO(file_bytes))
                except Exception:
                    tables = pd.read_html(io.BytesIO(file_bytes))
                    if tables:
                        df = tables[0]
        elif os.path.exists(NOMEN_FILE):
            try:
                df = pd.read_excel(NOMEN_FILE)
            except Exception:
                tables = pd.read_html(NOMEN_FILE)
                if tables:
                    df = tables[0]
    except Exception as e:
        st.error(f"Грешка при четене на номенклатурата: {e}")

    if df is None or df.empty:
        return pd.DataFrame(columns=["id", "name", "barcode", "norm_name"])

    df.columns = [str(c).strip() for c in df.columns]
    id_col = None
    name_col = None
    barcode_col = None

    for c in df.columns:
        cl = c.lower()
        if id_col is None and any(k in cl for k in ["арт", "код", "id", "номер", "№"]):
            id_col = c
        elif name_col is None and any(k in cl for k in ["име", "наименование", "артикул", "стока", "name"]):
            name_col = c
        elif barcode_col is None and any(k in cl for k in ["баркод", "barcode", "ean"]):
            barcode_col = c

    if id_col is None:
        id_col = df.columns[0]
    if name_col is None:
        name_col = df.columns[1] if len(df.columns) > 1 else df.columns[0]

    res = pd.DataFrame()
    res["id"] = df[id_col].astype(str).str.replace(r"\.0$", "", regex=True).str.strip()
    res["name"] = df[name_col].astype(str).str.strip()
    res["barcode"] = df[barcode_col].astype(str).str.replace(r"\.0$", "", regex=True).str.strip() if barcode_col else ""
    res = res[res["id"].str.isdigit()].copy()
    res["norm_name"] = res["name"].apply(normalize_text)
    return res.reset_index(drop=True)

# ==========================================
# 5. СХЕМИ ЗА GEMINI (PYDANTIC)
# ==========================================
class InvoiceRow(BaseModel):
    invoice_row_no: int = Field(description="Пореден номер на реда от фактурата (1, 2, 3...)")
    raw_name: str = Field(description="Точното наименование на артикула от фактурата")
    barcode: Optional[str] = Field(default="", description="Баркод/EAN ако е изписан на реда")
    raw_qty: float = Field(description="Количеството, изписано в колона Количество/Брой на фактурата")
    pieces_per_pack: int = Field(default=1, description="Брой единични бройки в стек/кашон САМО ако цената в колоната е за целия стек/кашон (напр. /X 12/, /X 6/, /X 24/), иначе 1")
    unit_price_no_vat: float = Field(description="Единична цена БЕЗ ДДС (след търговска отстъпка). Ако е бонус ред с 100% отстъпка или сума 0.00, върни 0.0!")
    net_line_total: float = Field(description="Крайна нетна сума без ДДС на този ред от колона Стойност/Сума (0.0 ако е бонус/100% отстъпка)")
    is_bonus_zero: bool = Field(default=False, description="True ако редът е бонус/подарък, има 100% отстъпка (на същия ред или на ред отдолу -100%) или крайната му стойност е 0.00")

class ExtractedInvoice(BaseModel):
    invoice_number: str = Field(default="", description="Номер на фактурата (10 цифри обикновено)")
    invoice_date: str = Field(default="", description="Дата на фактурата във формат DD.MM.YYYY")
    supplier_name: str = Field(default="", description="Име на фирмата ДОСТАВЧИК (издател на фактурата, НИКОГА купувача СТЕО 17 ЕООД)")
    supplier_eik: str = Field(default="", description="ЕИК/БУЛСТАТ на доставчика (НИКОГА 205840843)")
    currency: str = Field(default="EUR", description="Валута на фактурата (EUR или BGN)")
    rows: List[InvoiceRow] = Field(description="Всички стокови редове поред от 1 до последния ред преди общата сума")

class MatchedItem(BaseModel):
    invoice_row_no: int
    nomenclature_id: Optional[str] = Field(default=None, description="Точният Арт № от предоставения списък или null ако няма съвпадение")

class MatchedBatch(BaseModel):
    matches: List[MatchedItem]

# ==========================================
# 6. GEMINI API ИЗВИКВАНИЯ
# ==========================================
def get_gemini_client():
    if not GEMINI_API_KEY:
        return None
    if GEMINI_API_KEY.startswith("AQ."):
        return genai.Client(
            api_key=GEMINI_API_KEY,
            http_options=types.HttpOptions(
                api_version="v1alpha",
                headers={"x-goog-api-key": GEMINI_API_KEY}
            )
        )
    return genai.Client(api_key=GEMINI_API_KEY)

def generate_with_fallback(client, contents, schema, temperature=0.05):
    models_to_try = ["gemini-3.1-flash-lite", "gemini-3-flash-preview"]
    last_err = None
    used_model = models_to_try[0]
    for model_name in models_to_try:
        for attempt in range(2):
            try:
                used_model = model_name
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=temperature,
                    ),
                )
                return resp.parsed, used_model
            except Exception as e:
                last_err = e
                err_str = str(e)
                if "429" in err_str or "503" in err_str or "504" in err_str:
                    time.sleep(2.5)
                    continue
                break
    raise RuntimeError(f"Грешка от Gemini API ({used_model}): {last_err}")

def compress_image_for_api(file_bytes: bytes, max_size: int = 1400) -> bytes:
    img = Image.open(io.BytesIO(file_bytes))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_size:
        ratio = max_size / float(max(w, h))
        img = img.resize((int(w * ratio), int(h * ratio)), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=86, optimize=True)
    return out.getvalue()

def extract_invoice_data(client, file_bytes: bytes, mime_type: str) -> tuple[ExtractedInvoice, str]:
    prompt = """
Разчети тази фактура / стокова разписка до последния ред с максимална точност:
1. ДОСТАВЧИК: Извлечи името и ЕИК на ДОСТАВЧИКА (издателя). НИКОГА не взимай купувача "СТЕО 17 ЕООД" (ЕИК 205840843)!
2. ВСИЧКИ РЕДОВЕ ПОРЕД: Извлечи всеки номериран стоков ред от 1 до края преди общата сума. НЕ пропускай и НЕ сливай сходни редове (напр. 10 бр. и 2 бр. от един и същ чипс на два отделни реда).
3. БОНУС РЕДОВЕ И 100% ОТСТЪПКА (МНОГО ВАЖНО!):
   - Ако на реда има колона "Арт. отст %" = 100.00, или колона "Сума" / "Стойност" = 0.00, или веднага под реда има ред "100% Търг. Отстъпка -XX.XX" (равна на стойността му), задай is_bonus_zero = true, unit_price_no_vat = 0.0 и net_line_total = 0.0!
   - НЕ създавай отделен ред за самата отстъпка ("100% Търг. Отстъпка").
   - Ако под артикула има частична отстъпка на нов ред (-X.XX), извади я от стойността на артикула.
4. КОЛИЧЕСТВО И СТЕКОВЕ/КАШОНИ:
   - Провери математически всеки ред: raw_qty * unit_price_no_vat трябва да съответства на net_line_total (за да не смесиш количеството със съседен ред при колони Партида/Срок).
   - Ако на фактурата количеството е в кашони/стекове (напр. 1 кашон) и в името пише /X 12/, /X 6/, /X 24/, а цената е за целия кашон, сложи pieces_per_pack = 12 (или 6, 24). Ако количеството вече е в единични бройки (напр. 10 бр. или 2 бр.) и цената е за 1 брой, остави pieces_per_pack = 1!
"""
    if "pdf" in mime_type.lower():
        part = types.Part.from_bytes(data=file_bytes, mime_type="application/pdf")
    else:
        comp_bytes = compress_image_for_api(file_bytes)
        part = types.Part.from_bytes(data=comp_bytes, mime_type="image/jpeg")

    return generate_with_fallback(client, [part, prompt], ExtractedInvoice, temperature=0.05)

# ==========================================
# 7. СВЪРЗВАНЕ С НОМЕНКЛАТУРА + СПЕЦИАЛНИ ПРАВИЛА
# ==========================================
def check_explicit_rules_and_barcode(row: InvoiceRow, nomen_df: pd.DataFrame, rules_text: str) -> Optional[str]:
    if row.barcode and len(row.barcode) >= 6:
        b_match = nomen_df[nomen_df["barcode"] == row.barcode.strip()]
        if not b_match.empty:
            return str(b_match.iloc[0]["id"])

    raw_lower = row.raw_name.lower()
    if "mizo" in raw_lower and ("1 л" in raw_lower or "1л" in raw_lower or "1.0" in raw_lower):
        return "4"
    if "бианчи" in raw_lower and ("1кг" in raw_lower or "1 кг" in raw_lower):
        return "1"

    for line in rules_text.splitlines():
        line_clean = line.strip()
        if not line_clean or "липсва" in line_clean.lower() or "празен" in line_clean.lower():
            continue
        m_id = re.search(r"(?:арт\.?\s*№?|код)\s*(\d+)", line_clean, flags=re.IGNORECASE)
        if m_id:
            target_id = m_id.group(1)
            prefix = re.split(r"влиза|->|=>|арт", line_clean, flags=re.IGNORECASE)[0]
            keywords = [w for w in re.findall(r"[а-яa-z0-9]{3,}", prefix.lower()) if w not in ("всички", "разфасовки", "сортове", "под")]
            if keywords and all(k in raw_lower for k in keywords):
                if target_id in set(nomen_df["id"]):
                    return target_id
    return None

def match_rows_with_nomenclature(client, rows: List[InvoiceRow], nomen_df: pd.DataFrame, rules_text: str) -> dict[int, Optional[str]]:
    result_map: dict[int, Optional[str]] = {}
    unmatched_rows = []

    for r in rows:
        forced_id = check_explicit_rules_and_barcode(r, nomen_df, rules_text)
        if forced_id is not None:
            result_map[r.invoice_row_no] = forced_id
        else:
            unmatched_rows.append(r)

    if not unmatched_rows or nomen_df.empty:
        return result_map

    catalog_lines = [f"{row.id}: {row.name}" for row in nomen_df.itertuples()]
    catalog_str = "\n".join(catalog_lines)

    items_to_match = []
    for r in unmatched_rows:
        cleaned = clean_supplier_prefix_suffix(r.raw_name)
        items_to_match.append(f"Ред {r.invoice_row_no}: {cleaned} (оригинал: {r.raw_name})")
    items_str = "\n".join(items_to_match)

    prompt = f"""
Свържи всеки ред от фактурата с най-точния артикул от НОМЕНКЛАТУРАТА.
ПРАВИЛА:
1. Връщай САМО съществуващ номер (ID) от списъка по-долу. Ако артикулът липсва в номенклатурата (напр. Трапезна вода Сердика), върни null.
2. СПАЗВАЙ ГРАМАЖА И ОБЕМА: 500мл (0.5л) НЕ е 700мл или 200мл! 250мл НЕ е 500мл! 120гр НЕ е 250гр!
3. СПАЗВАЙ КАТЕГОРИЯТА: Солени бисквити (Чизи/Юлкер) НЕ са шоколад! Вафли/бисквити НЕ са списания/вестници!
4. ТРАНСЛИТЕРАЦИЯ: ХЕЛЛ=Хел, КСИКСО=Хихо, АЙС КОФИ=Хел Кафе, МОНСТЪР=Monster, ФЮЗТИЙ=Fuzetea, ЛАВАЦА=Лаваца, ЧИЗИ=Chizi, ЛОТО=Lotto, ЕТА=Ети.
5. СПЕЦИАЛНИ ПРАВИЛА ОТ ПОТРЕБИТЕЛЯ:
{rules_text}

АРТИКУЛИ ОТ ФАКТУРАТА:
{items_str}

ПЪЛНА НОМЕНКЛАТУРА (ID: Име):
{catalog_str}
"""
    try:
        parsed, _ = generate_with_fallback(client, [prompt], MatchedBatch, temperature=0.05)
        valid_ids = set(nomen_df["id"])
        for m in parsed.matches:
            if m.nomenclature_id and str(m.nomenclature_id).strip() in valid_ids:
                result_map[m.invoice_row_no] = str(m.nomenclature_id).strip()
            else:
                result_map[m.invoice_row_no] = None
    except Exception as e:
        st.warning(f"Частично свързване с номенклатурата: {e}")
        for r in unmatched_rows:
            result_map[r.invoice_row_no] = None

    return result_map

# ==========================================
# 8. СПЕЦИАЛНИ ПРЕИЗЧИСЛЕНИЯ НА РАЗФАСОВКИ
# ==========================================
def apply_unit_conversions(art_id: str, art_name: str, raw_name: str, qty: float, price_no_vat: float, is_bonus: bool) -> tuple[str, float, float]:
    combined = f"{raw_name} {art_name}".lower()
    final_id = str(art_id).strip() if art_id else ""

    # 1. Mizo barista 1л / Мляко 1л -> Арт № 4 (Мляко 50мл) x 20
    if ("mizo" in combined and ("1 л" in combined or "1л" in combined or "1.0" in combined)) or final_id == "4":
        if "mizo" in combined or ("мляко" in combined and ("1 л" in combined or "1л" in combined)):
            final_id = "4"
            qty = qty * 20.0
            price_no_vat = 0.0 if is_bonus else (price_no_vat / 20.0)
            return final_id, qty, price_no_vat

    # 2. Кафе Бианчи 1кг -> Арт № 1 x 140
    if ("бианчи" in combined and ("1кг" in combined or "1 кг" in combined)) or final_id == "1":
        if "бианчи" in combined:
            final_id = "1"
            qty = qty * 140.0
            price_no_vat = 0.0 if is_bonus else (price_no_vat / 140.0)
            return final_id, qty, price_no_vat

    # 3. Кафе Лаваца дози 100 бр. -> x 100
    if "лаваца" in combined and "100" in combined:
        qty = qty * 100.0
        price_no_vat = 0.0 if is_bonus else (price_no_vat / 100.0)
        return final_id, qty, price_no_vat

    # 4. Мед 30 бр./15 гр. -> x 30
    if "мед" in combined and "30" in combined:
        qty = qty * 30.0
        price_no_vat = 0.0 if is_bonus else (price_no_vat / 30.0)
        return final_id, qty, price_no_vat

    # 5. Сметана айриш 10 бр. -> x 10
    if ("сметана" in combined and "айриш" in combined and "10" in combined):
        qty = qty * 10.0
        price_no_vat = 0.0 if is_bonus else (price_no_vat / 10.0)
        return final_id, qty, price_no_vat

    return final_id, qty, (0.0 if is_bonus else price_no_vat)

# ==========================================
# 9. ИЗГРАЖДАНЕ НА ТАБЛИЦА ЗА ДОКУМЕНТ
# ==========================================
def build_invoice_dataframe(extracted: ExtractedInvoice, nomen_df: pd.DataFrame, rules_text: str, client) -> pd.DataFrame:
    id_to_name = dict(zip(nomen_df["id"], nomen_df["name"]))
    match_map = match_rows_with_nomenclature(client, extracted.rows, nomen_df, rules_text)
    eur_rate = 1.95583 if extracted.currency.upper() == "BGN" else 1.0

    records = []
    for idx, r in enumerate(extracted.rows, start=1):
        is_bonus = bool(r.is_bonus_zero or r.unit_price_no_vat <= 0.00001 or r.net_line_total <= 0.00001)
        pack = max(1, int(r.pieces_per_pack or 1))

        # Математическа проверка на количеството спрямо нетната сума на реда
        qty = float(r.raw_qty)
        unit_no_vat = 0.0 if is_bonus else float(r.unit_price_no_vat)
        if not is_bonus and r.net_line_total > 0 and unit_no_vat > 0:
            expected_total = qty * unit_no_vat
            if abs(expected_total - r.net_line_total) > 0.15:
                calc_qty = round(r.net_line_total / unit_no_vat)
                if calc_qty >= 1 and abs(calc_qty * unit_no_vat - r.net_line_total) <= 0.15:
                    qty = float(calc_qty)

        if pack > 1:
            qty = qty * pack
            if not is_bonus:
                unit_no_vat = unit_no_vat / pack

        if eur_rate != 1.0 and not is_bonus:
            unit_no_vat = unit_no_vat / eur_rate

        matched_id = match_map.get(r.invoice_row_no) or ""
        matched_name = id_to_name.get(matched_id, r.raw_name)

        matched_id, qty, unit_no_vat = apply_unit_conversions(
            matched_id, matched_name, r.raw_name, qty, unit_no_vat, is_bonus
        )
        matched_name = id_to_name.get(matched_id, r.raw_name)

        price_no_vat_round = 0.0 if is_bonus else round(unit_no_vat, 4)
        price_with_vat_round = 0.0 if is_bonus else round(unit_no_vat * 1.20, 4)

        records.append({
            "№": idx,
            "Артикул": matched_name,
            "Количество": int(qty) if qty == int(qty) else round(qty, 3),
            "Доставна цена с ДДС": price_with_vat_round,
            "Доставна цена без ДДС": price_no_vat_round,
            "Артикулен номер": matched_id,
            "_Проверка (Фактура -> Номенклатура)": r.raw_name,
            "_is_bonus": is_bonus,
        })

    return pd.DataFrame(records)

def make_icash_excel(df: pd.DataFrame) -> bytes:
    out_df = pd.DataFrame({
        "Артикул": df["Артикул"],
        "Количество": df["Количество"],
        "Доставна цена с ДДС": df["Доставна цена с ДДС"],
        "Доставна цена без ДДС": df["Доставна цена без ДДС"],
        "Артикулен номер": df["Артикулен номер"],
        "Партида": "",
        "Срок на годност": "",
        "Сериен номер": "",
        "Мярка": "бр.",
        "Отстъпка %": 0,
        "ДДС %": 20,
        "Забележка": ""
    })
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        out_df.to_excel(writer, index=False, sheet_name="Import")
    return buf.getvalue()

# ==========================================
# 10. СТРАНИЧЕН ПАНЕЛ (SIDEBAR)
# ==========================================
with st.sidebar:
    if GEMINI_API_KEY:
        st.success("Google Gemini API Key: Активен ✅")
    else:
        st.error("Липсва GEMINI_API_KEY в Secrets!")

    st.header("1. Номенклатура")
    uploaded_nomen = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    if uploaded_nomen is not None:
        nomen_df = load_nomenclature(uploaded_nomen.getvalue(), uploaded_nomen.name)
    else:
        nomen_df = load_nomenclature()

    if not nomen_df.empty:
        st.info(f"Използва се локален nomenklatura.xls ({len(nomen_df)} артикула)")
    else:
        st.warning("Няма заредена номенклатура.")

    st.header("2. Специални правила (Памет)")
    if "rules_text" not in st.session_state:
        st.session_state["rules_text"] = load_rules()

    edited_rules = st.text_area(
        "Правила за съответствия и изключения:",
        value=st.session_state["rules_text"],
        height=160,
        key="rules_editor_area"
    )
    if st.button("Запази правилата завинаги", use_container_width=True):
        st.session_state["rules_text"] = edited_rules
        ok, msg = save_rules_everywhere(edited_rules)
        if ok:
            st.success(msg)
        else:
            st.error(msg)

    st.download_button(
        "Изтегли обновения rules.txt",
        data=st.session_state["rules_text"].encode("utf-8"),
        file_name="rules.txt",
        mime="text/plain",
        use_container_width=True
    )

    st.header("3. Връзка с I-CASH (Чернова)")
    icash_url_input = st.text_input("I-CASH API URL", value=ICASH_API_URL)
    if st.button("Свържи се с I-CASH", use_container_width=True):
        if ICashClient is None:
            st.error("Липсва файлът icash_api.py в хранилището.")
        elif not ICASH_API_KEY or not ICASH_SECRET_KEY:
            st.error("Липсват ICASH_API_KEY или ICASH_SECRET_KEY в Secrets.")
        else:
            try:
                client_icash = ICashClient(
                    api_key=ICASH_API_KEY,
                    secret_key=ICASH_SECRET_KEY,
                    warehouse_id=int(ICASH_STOCK_ID),
                    user_id=int(ICASH_USER_ID),
                    base_url=icash_url_input
                )
                client_icash.authenticate()
                st.session_state["icash_client"] = client_icash
                st.session_state["icash_warehouses"] = client_icash.get_warehouses()
                st.session_state["icash_suppliers"] = client_icash.get_suppliers()
                st.success("Успешна връзка с I-CASH!")
            except Exception as e:
                st.error(f"Грешка при вход: {e}")

    if "icash_client" in st.session_state:
        st.success("Свързан с I-CASH ✅")

# ==========================================
# 11. ОСНОВЕН ЕКРАН
# ==========================================
st.title("Автоматичен импорт на фактури")

uploaded_files = st.file_uploader(
    "Качете снимки или PDF на фактури (може и няколко наведнъж)",
    type=["jpg", "jpeg", "png", "webp", "pdf"],
    accept_multiple_files=True
)

if st.button("Генерирай файлове за импорт", type="primary"):
    if not uploaded_files:
        st.warning("Моля, качете поне една снимка или PDF на фактура.")
    elif not GEMINI_API_KEY:
        st.error("Липсва GEMINI_API_KEY в настройките (Secrets).")
    else:
        g_client = get_gemini_client()
        processed_docs = []
        progress = st.progress(0)
        status_box = st.empty()

        for i, up_file in enumerate(uploaded_files):
            status_box.info(f"Обработка на документ {i + 1} от {len(uploaded_files)}: {up_file.name}...")
            try:
                extracted, model_used = extract_invoice_data(g_client, up_file.getvalue(), up_file.type or "image/jpeg")
                df_doc = build_invoice_dataframe(extracted, nomen_df, st.session_state["rules_text"], g_client)
                processed_docs.append({
                    "filename": up_file.name,
                    "extracted": extracted,
                    "model_used": model_used,
                    "df": df_doc
                })
            except Exception as e:
                st.error(f"Грешка при обработка на {up_file.name}: {e}")
            progress.progress((i + 1) / len(uploaded_files))
            if i + 1 < len(uploaded_files):
                time.sleep(1.0)

        status_box.empty()
        st.session_state["processed_docs"] = processed_docs

# ==========================================
# 12. ПОКАЗВАНЕ НА РЕЗУЛТАТИ И ЗАПИС В I-CASH
# ==========================================
if "processed_docs" in st.session_state and st.session_state["processed_docs"]:
    docs = st.session_state["processed_docs"]
    nomen_options = [f"{r.id} - {r.name}" for r in nomen_df.itertuples()] if not nomen_df.empty else []
    id_to_name = dict(zip(nomen_df["id"], nomen_df["name"])) if not nomen_df.empty else {}

    for doc_idx, doc in enumerate(docs):
        ext: ExtractedInvoice = doc["extracted"]
        df_curr: pd.DataFrame = doc["df"]

        st.markdown("---")
        st.subheader(
            f"Документ {doc_idx + 1}/{len(docs)}: Фактура No {ext.invoice_number or 'N/A'} ({doc['filename']})"
        )
        st.caption(
            f"Валута: {ext.currency} | Модел: {doc['model_used']} | Разчетен доставчик: {ext.supplier_name} | ЕИК: {ext.supplier_eik}"
        )

        # Бързо обучение на ред от фактурата
        with st.expander("Бързо търсене в номенклатурата и запомняне занапред:", expanded=True):
            c1, c2, c3 = st.columns([2, 2, 1])
            row_labels = [f"Ред {r['№']}: {r['_Проверка (Фактура -> Номенклатура)']}" for _, r in df_curr.iterrows()]
            with c1:
                sel_row_label = st.selectbox("1. Избери ред от фактурата:", row_labels, key=f"sel_row_{doc_idx}")
            with c2:
                sel_nomen_label = st.selectbox(
                    "2. Търси по име или Арт №:",
                    options=[""] + nomen_options,
                    placeholder="Напиши част от име или номер...",
                    key=f"sel_nom_{doc_idx}"
                )
            with c3:
                st.write("")
                st.write("")
                if st.button("Приложи и запомни", key=f"btn_learn_{doc_idx}", use_container_width=True):
                    if sel_nomen_label:
                        chosen_id = sel_nomen_label.split(" - ")[0].strip()
                        chosen_name = id_to_name.get(chosen_id, "")
                        row_num = int(sel_row_label.split(":")[0].replace("Ред", "").strip())
                        raw_txt = df_curr.loc[df_curr["№"] == row_num, "_Проверка (Фактура -> Номенклатура)"].values[0]

                        df_curr.loc[df_curr["№"] == row_num, "Артикулен номер"] = chosen_id
                        df_curr.loc[df_curr["№"] == row_num, "Артикул"] = chosen_name
                        st.session_state["processed_docs"][doc_idx]["df"] = df_curr

                        clean_key = clean_supplier_prefix_suffix(raw_txt)
                        new_rule_line = f"- {clean_key} влиза под Арт № {chosen_id} ({chosen_name})."
                        if new_rule_line not in st.session_state["rules_text"]:
                            updated_rules = st.session_state["rules_text"].rstrip() + "\n" + new_rule_line + "\n"
                            st.session_state["rules_text"] = updated_rules
                            ok, msg = save_rules_everywhere(updated_rules)
                            if ok:
                                st.success(f"Приложено и {msg}")
                            else:
                                st.warning(msg)
                        st.rerun()

        display_cols = [
            "№",
            "Артикул",
            "Количество",
            "Доставна цена с ДДС",
            "Доставна цена без ДДС",
            "Артикулен номер",
            "_Проверка (Фактура -> Номенклатура)"
        ]
        table_height = (len(df_curr) + 1) * 36 + 12

        edited_df = st.data_editor(
            df_curr[display_cols],
            hide_index=True,
            use_container_width=True,
            height=table_height,
            disabled=["№", "_Проверка (Фактура -> Номенклатура)"],
            key=f"editor_{doc_idx}"
        )
        st.session_state["processed_docs"][doc_idx]["df"].update(edited_df)

        st.download_button(
            f"Изтегли import_{ext.invoice_number or doc_idx + 1}.xlsx",
            data=make_icash_excel(edited_df),
            file_name=f"import_{ext.invoice_number or doc_idx + 1}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dl_xlsx_{doc_idx}"
        )

        # Изпращане на единичен документ в I-CASH
        if "icash_client" in st.session_state:
            with st.expander(f"Изпрати Фактура {ext.invoice_number or doc_idx + 1} като ЧЕРНОВА в I-CASH", expanded=True):
                warehouses = st.session_state.get("icash_warehouses", [])
                suppliers = st.session_state.get("icash_suppliers", [])

                wh_options = [f"{w.get('id')} - {w.get('name')}" for w in warehouses] or [f"{ICASH_STOCK_ID} - Обект 1"]
                sup_options = [f"{s.get('id')} - {s.get('name')} (ЕИК: {s.get('eik', '')})" for s in suppliers]

                default_sup_idx = 0
                for s_i, s in enumerate(suppliers):
                    s_eik = str(s.get("eik", "")).strip()
                    s_name = str(s.get("name", "")).lower()
                    if (ext.supplier_eik and s_eik and ext.supplier_eik in s_eik) or (
                        ext.supplier_name and any(w in s_name for w in ext.supplier_name.lower().split() if len(w) > 3)
                    ):
                        default_sup_idx = s_i
                        break

                col_w, col_s = st.columns(2)
                with col_w:
                    chosen_wh = st.selectbox("Обект / Склад", wh_options, key=f"wh_{doc_idx}")
                with col_s:
                    chosen_sup = st.selectbox(
                        "Доставчик (автоматично или по избор)",
                        sup_options if sup_options else ["0 - По подразбиране"],
                        index=default_sup_idx,
                        key=f"sup_{doc_idx}"
                    )

                doc["selected_wh_id"] = int(chosen_wh.split(" - ")[0])
                doc["selected_sup_id"] = int(chosen_sup.split(" - ")[0])

                if st.button(f"Запиши Фактура {ext.invoice_number or doc_idx + 1} като ЧЕРНОВА в I-CASH", key=f"send_one_{doc_idx}"):
                    try:
                        ic_client = st.session_state["icash_client"]
                        res = ic_client.create_delivery_draft(
                            items_df=edited_df,
                            supplier_id=doc["selected_sup_id"],
                            warehouse_id=doc["selected_wh_id"],
                            invoice_number=ext.invoice_number,
                            invoice_date=ext.invoice_date
                        )
                        st.success(f"Успешно създадена ЧЕРНОВА в I-CASH! Операция № {res.get('delivery_id', '')}")
                        for warn in res.get("warnings", []):
                            st.warning(warn)
                    except Exception as e:
                        st.error(f"Грешка при запис в I-CASH: {e}")

    # Бутон за масово записване на всички чернови наведнъж
    if len(docs) >= 2 and "icash_client" in st.session_state:
        st.markdown("---")
        if st.button(f"Запиши ВСИЧКИ {len(docs)} фактури като отделни ЧЕРНОВИ в I-CASH наведнъж", type="primary", use_container_width=True):
            ic_client = st.session_state["icash_client"]
            for doc_idx, doc in enumerate(docs):
                ext = doc["extracted"]
                df_send = doc["df"]
                try:
                    res = ic_client.create_delivery_draft(
                        items_df=df_send,
                        supplier_id=doc.get("selected_sup_id", 0),
                        warehouse_id=doc.get("selected_wh_id", int(ICASH_STOCK_ID)),
                        invoice_number=ext.invoice_number,
                        invoice_date=ext.invoice_date
                    )
                    st.success(f"Документ {doc_idx + 1} ({ext.invoice_number}): Чернова № {res.get('delivery_id', '')}")
                    for warn in res.get("warnings", []):
                        st.warning(f"Документ {doc_idx + 1}: {warn}")
                except Exception as e:
                    st.error(f"Грешка при Документ {doc_idx + 1}: {e}")
