import streamlit as st
import pandas as pd
import io
import os
import re
import json
import base64
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from PIL import Image
from pydantic import BaseModel, Field
from typing import List, Optional
from google import genai
from google.genai import types

try:
    from icash_api import ICashClient
except ImportError:
    ICashClient = None

st.set_page_config(page_title="Автоматичен импорт на фактури", layout="wide")

st.markdown("""
<style>
    .block-container {
        padding-top: 1.5rem;
        padding-bottom: 2rem;
    }
    div[data-testid="stDataFrame"] {
        width: 100%;
    }
</style>
""", unsafe_allow_html=True)

GITHUB_REPO = "sa9026mm/fakturi-import"
RULES_FILE = "rules.txt"
NOMENCLATURE_FILE = "nomenklatura.xls"


def get_secret(key_name: str, default: str = "") -> str:
    try:
        if key_name in st.secrets:
            return str(st.secrets[key_name]).strip()
    except Exception:
        pass
    return os.environ.get(key_name, default).strip()


def load_rules() -> str:
    if os.path.exists(RULES_FILE):
        try:
            with open(RULES_FILE, "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            pass
    return ""


def save_rules_to_github(new_rules_text: str) -> tuple[bool, str]:
    try:
        with open(RULES_FILE, "w", encoding="utf-8") as f:
            f.write(new_rules_text)
    except Exception as e:
        return False, f"Грешка при локален запис: {e}"

    token = get_secret("GITHUB_TOKEN")
    if not token:
        return False, "Липсва GITHUB_TOKEN в Secrets на Streamlit."

    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{RULES_FILE}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "Streamlit-Fakturi-Import"
    }

    sha = None
    try:
        req = urllib.request.Request(api_url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            sha = data.get("sha")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return False, f"GitHub GET грешка: HTTP {e.code}"
    except Exception as e:
        return False, f"GitHub връзка грешка: {e}"

    payload = {
        "message": "Update rules.txt from Streamlit app",
        "content": base64.b64encode(new_rules_text.encode("utf-8")).decode("utf-8")
    }
    if sha:
        payload["sha"] = sha

    try:
        req = urllib.request.Request(
            api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json"},
            method="PUT"
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status in (200, 201):
                return True, "Запазено завинаги в GitHub!"
            return False, f"Неочакван статус от GitHub: {resp.status}"
    except urllib.error.HTTPError as e:
        return False, f"Грешка при запис в GitHub: HTTP Error {e.code}: {e.reason}"
    except Exception as e:
        return False, f"Грешка при запис в GitHub: {e}"


def load_nomenclature(uploaded_file=None) -> pd.DataFrame:
    df = None
    if uploaded_file is not None:
        name = uploaded_file.name.lower()
        if name.endswith(".csv"):
            df = pd.read_csv(uploaded_file)
        else:
            df = pd.read_excel(uploaded_file)
    elif os.path.exists(NOMENCLATURE_FILE):
        df = pd.read_excel(NOMENCLATURE_FILE)
    elif os.path.exists("nomenklatura.xlsx"):
        df = pd.read_excel("nomenklatura.xlsx")
    elif os.path.exists("nomenklatura.csv"):
        df = pd.read_csv("nomenklatura.csv")

    if df is None or df.empty:
        return pd.DataFrame(columns=["art_no", "name", "barcode"])

    cols = [str(c).strip().lower() for c in df.columns]
    art_col = df.columns[0]
    name_col = df.columns[1] if len(df.columns) > 1 else df.columns[0]
    barcode_col = None

    for i, c in enumerate(cols):
        if any(k in c for k in ["код", "номер", "арт", "id", "sku", "code", "no"]):
            art_col = df.columns[i]
            break
    for i, c in enumerate(cols):
        if any(k in c for k in ["име", "наименование", "артикул", "стока", "name", "product"]):
            if df.columns[i] != art_col:
                name_col = df.columns[i]
                break
    for i, c in enumerate(cols):
        if any(k in c for k in ["баркод", "barcode", "ean", "gtin"]):
            barcode_col = df.columns[i]
            break

    res = pd.DataFrame()
    res["art_no"] = df[art_col].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    res["name"] = df[name_col].astype(str).str.strip()
    if barcode_col is not None:
        res["barcode"] = df[barcode_col].fillna("").astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    else:
        res["barcode"] = ""

    res = res[(res["art_no"] != "") & (res["art_no"].str.lower() != "nan") & (res["name"] != "") & (res["name"].str.lower() != "nan")]
    return res.drop_duplicates(subset=["art_no"]).reset_index(drop=True)


TRANSLIT_MAP = {
    "хейнекен": "heineken", "хайнекен": "heineken",
    "пепси": "pepsi", "миринда": "mirinda", "севън ъп": "7up",
    "кока кола": "coca cola", "фанта": "fanta", "спрайт": "sprite",
    "швепс": "schweppes", "монстър": "monster", "фюзтий": "fuzetea",
    "хихо": "xixo", "ксиксо": "xixo", "хел": "hell", "хелл": "hell",
    "милка": "milka", "орео": "oreo", "тук": "tuc", "барни": "barni",
    "сникърс": "snickers", "марс": "mars", "туикс": "twix", "баунти": "bounty",
    "кит кат": "kitkat", "нескафе": "nescafe", "якобс": "jacobs",
    "лаваца": "lavazza", "бианчи": "bianchi", "мизо": "mizo",
    "липтон": "lipton", "нести": "nesteа", "ариана": "ariana",
    "загорка": "zagorka", "шуменско": "shumensko", "пиринско": "pirinsko",
    "старопрамен": "staropramen", "девин": "devin", "банкя": "bankya",
    "велинград": "velingrad", "горна баня": "gorna banya",
    "бейк ролс": "bake rolls", "севън дейс": "7 days", "лото": "lotto",
    "чизи": "chizi cheezy", "юлкер": "ulker", "лейс": "lays",
    "чио": "chio", "лоакер": "loacker", "фит спо": "fit spo", "фитспо": "fit spo",
    "ббб": "bbb", "към.": "шоколад", "ш-д": "шоколад",
    "б-ти": "бисквити", "б-ки": "бисквити", "б-с": "бисквити бонбони",
    "кр-н": "кроасан", "ваф.": "вафла", "в-ла": "вафла",
    "теч.шоколад": "течен шоколад"
}


def normalize_for_search(text: str) -> str:
    t = text.lower()
    t = re.sub(r"^\d{5,8}\s+", "", t)
    t = re.sub(r"/\s*(x|х)?\s*\d+\s*(бр\.?)?\s*/?$", "", t, flags=re.IGNORECASE)
    for bg, en in TRANSLIT_MAP.items():
        if bg in t:
            t = t + " " + en
    t = re.sub(r"(\d+)[.,](\d+)\s*л\b", lambda m: f"{int(float(m.group(1)+'.'+m.group(2))*1000)}мл {m.group(1)}.{m.group(2)}л", t)
    t = re.sub(r"[^a-zа-я0-9\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def get_top_candidates(invoice_items: List[str], nomen_df: pd.DataFrame, max_total: int = 90) -> str:
    if len(nomen_df) <= max_total:
        return "\n".join(f"{r.art_no}: {r.name}" for r in nomen_df.itertuples())

    nomen_records = []
    for r in nomen_df.itertuples():
        norm = normalize_for_search(r.name)
        tokens = set(w for w in norm.split() if len(w) >= 2)
        nomen_records.append((r.art_no, r.name, tokens))

    selected_art_nos = set()
    per_item_limit = max(8, max_total // max(1, len(invoice_items)))

    for item in invoice_items:
        q_norm = normalize_for_search(item)
        q_tokens = set(w for w in q_norm.split() if len(w) >= 2)
        if not q_tokens:
            continue
        scored = []
        for art_no, orig_name, n_tokens in nomen_records:
            if not n_tokens:
                continue
            overlap = len(q_tokens & n_tokens)
            if overlap > 0:
                score = overlap / (len(q_tokens) + 0.35 * len(n_tokens))
                scored.append((score, art_no))
        scored.sort(key=lambda x: x[0], reverse=True)
        for _, art_no in scored[:per_item_limit]:
            selected_art_nos.add(art_no)

    for always_id in ["1", "4", "10", "16"]:
        if always_id in set(nomen_df["art_no"]):
            selected_art_nos.add(always_id)

    sub = nomen_df[nomen_df["art_no"].isin(selected_art_nos)]
    return "\n".join(f"{r.art_no}: {r.name}" for r in sub.itertuples())


def apply_custom_pack_rules(art_no: str, art_name: str, raw_name: str, qty: float, price_no_vat: float, nomen_df: pd.DataFrame):
    combined = f"{raw_name} {art_name}".lower()
    nomen_map = dict(zip(nomen_df["art_no"], nomen_df["name"]))

    # 1. Кафе Бианчи 1кг -> Арт № 1 (x140)
    if art_no == "1" or ("бианчи" in combined or "bianchi" in combined) and ("1кг" in combined or "1 кг" in combined or "1000" in combined):
        if "1" in nomen_map:
            art_no = "1"
            art_name = nomen_map["1"]
        if qty < 100:
            qty = round(qty * 140, 2)
            if price_no_vat > 0:
                price_no_vat = round(price_no_vat / 140.0, 4)
        return art_no, art_name, qty, price_no_vat

    # 2. Mizo barista / Мляко 1л -> Арт № 4 (x20)
    if art_no == "4" or (("mizo" in combined or "мизо" in combined or "мляко" in combined) and ("1л" in combined or "1 л" in combined or "barista" in combined)):
        if "4" in nomen_map:
            art_no = "4"
            art_name = nomen_map["4"]
        if qty < 150 or ("mizo" in combined or "мизо" in combined or "1л" in combined or "1 л" in combined):
            if price_no_vat > 0.25 or qty <= 100:
                qty = round(qty * 20, 2)
                if price_no_vat > 0:
                    price_no_vat = round(price_no_vat / 20.0, 4)
        return art_no, art_name, qty, price_no_vat

    # 3. Кафе Лаваца дози 100 бр. -> x100
    if ("лаваца" in combined or "lavazza" in combined) and ("дози" in combined or "100" in raw_name.lower()):
        if qty < 50:
            qty = round(qty * 100, 2)
            if price_no_vat > 0:
                price_no_vat = round(price_no_vat / 100.0, 4)
        return art_no, art_name, qty, price_no_vat

    # 4. Мед 30 бр./15 гр. -> x30
    if "мед" in combined and ("30" in raw_name.lower() or "15 гр" in raw_name.lower() or "15гр" in raw_name.lower()):
        if qty < 25:
            qty = round(qty * 30, 2)
            if price_no_vat > 0:
                price_no_vat = round(price_no_vat / 30.0, 4)
        return art_no, art_name, qty, price_no_vat

    # 5. Сметана айриш 10 бр./14гр. -> x10
    if ("сметана" in combined and ("айриш" in combined or "митрам" in combined)) and ("10" in raw_name.lower()):
        if qty < 50:
            qty = round(qty * 10, 2)
            if price_no_vat > 0:
                price_no_vat = round(price_no_vat / 10.0, 4)
        return art_no, art_name, qty, price_no_vat

    return art_no, art_name, qty, price_no_vat


class InvoiceRow(BaseModel):
    invoice_row_no: int = Field(description="Пореден номер на реда от фактурата (1, 2, 3...)")
    raw_name: str = Field(description="Точното наименование на стоката от фактурата")
    barcode: Optional[str] = Field(default="", description="Баркод / EAN ако е изписан")
    raw_qty: float = Field(description="Количеството от колоната Количество")
    pieces_per_pack: int = Field(default=1, description="Брой единични бройки в стек/кашон ако се фактурира на стек (напр. 6, 12, 24), иначе 1")
    unit_price_no_vat: float = Field(description="Единична цена БЕЗ ДДС за 1 бройка/стек след отстъпки. Ако има 100% отстъпка или сума 0.00, върни 0.0")
    net_line_total: float = Field(default=0.0, description="Обща стойност на реда БЕЗ ДДС от колона Стойност/Сума")
    is_bonus_zero: bool = Field(default=False, description="True ако редът е бонус/подарък с 100% отстъпка или крайна сума 0.00")


class ExtractedInvoice(BaseModel):
    supplier_name: str = Field(description="Име на фирмата ДОСТАВЧИК (издател на фактурата). НИКОГА не взимай купувача СТЕО 17 ЕООД!")
    supplier_eik: str = Field(default="", description="ЕИК/Булстат на доставчика (никога 205840843)")
    invoice_number: str = Field(default="", description="Номер на фактурата")
    currency: str = Field(default="EUR", description="Валута на документа (EUR или BGN)")
    rows: List[InvoiceRow]


class MatchedItem(BaseModel):
    invoice_row_no: int
    art_no: Optional[str] = Field(default=None, description="Точният Арт № от подадената номенклатура или null")


class MatchResponse(BaseModel):
    matches: List[MatchedItem]


def optimize_image(file_bytes: bytes) -> bytes:
    img = Image.open(io.BytesIO(file_bytes))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    max_dim = 1400
    if max(img.size) > max_dim:
        ratio = max_dim / float(max(img.size))
        new_size = (int(img.size[0] * ratio), int(img.size[1] * ratio))
        img = img.resize(new_size, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85, optimize=True)
    return buf.getvalue()


def make_gemini_client(api_key: str) -> genai.Client:
    if api_key.startswith("AQ."):
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                api_version="v1alpha",
                headers={"x-goog-api-key": api_key}
            )
        )
    return genai.Client(api_key=api_key)


def call_gemini_structured(client: genai.Client, contents, schema, primary_model: str = "gemini-3.1-flash-lite"):
    models_to_try = [primary_model]
    if primary_model != "gemini-3-flash-preview":
        models_to_try.append("gemini-3-flash-preview")

    last_err = None
    for model_name in models_to_try:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=schema,
                    temperature=0.05
                )
            )
            return resp.parsed, model_name
        except Exception as e:
            last_err = e
            continue
    raise last_err


def process_single_document(file_name: str, file_bytes: bytes, mime_type: str, api_key: str, nomen_df: pd.DataFrame, rules_text: str):
    client = make_gemini_client(api_key)

    if mime_type.startswith("image/"):
        proc_bytes = optimize_image(file_bytes)
        proc_mime = "image/jpeg"
    else:
        proc_bytes = file_bytes
        proc_mime = mime_type

    extract_prompt = """Ти си експертен счетоводен OCR асистент. Извлечи ВСИЧКИ редове от тази фактура / стокова разписка поред (от ред 1 до последния ред преди общата сума), БЕЗ да пропускаш и БЕЗ да сливаш редове със сходни имена!

КРИТИЧНИ ПРАВИЛА:
1. ДОСТАВЧИК: Извлечи фирмата ИЗДАТЕЛ (Доставчик) и нейния ЕИК. НИКОГА не взимай получателя 'СТЕО 17 ЕООД' (ЕИК 205840843).
2. ПЪЛНОТА НА РЕДОВЕТЕ: Извлечи всеки номериран ред от таблицата поред (1, 2, 3...). Дори два реда да имат близко име и еднаква цена (напр. различни вкусове Лоакер, Чио Чипс или подаръчни редове с #ПОД.), ги извади като отделни редове!
3. 100% ОТСТЪПКА И БОНУС РЕДОВЕ (ЦЕНА 0):
   - Ако в колона 'Арт. отст %' пише 100.00 или в колона 'Сума' / 'Стойност' пише 0.00 (напр. при Виста Авт, Яско Комерс, Кока-Кола), задай unit_price_no_vat = 0.0 и is_bonus_zero = true!
   - Ако веднага под даден артикул има ред '100% Търг. Отстъпка' с отрицателна сума, равна на стойността на артикула отгоре (напр. +11.50 и -11.50 при Кока-Кола ХБК), задай unit_price_no_vat = 0.0, is_bonus_zero = true и НЕ добавяй реда на отстъпката като отделен артикул!
   - Ако под артикул има частична отстъпка на нов ред (напр. -1.50), извади я от стойността на реда отгоре.
4. СТЕКОВЕ И КАШОНИ:
   - Внимавай дали количеството (raw_qty) е в бройки или в стекове/кашони!
   - Ако raw_qty е брой кашони/стекове (напр. 1 или 3 кашона) и цената unit_price_no_vat е цената на ЦЕЛИЯ кашон (напр. 11.50 за /X 12/ или 19.48 за /X 6/), посочи pieces_per_pack = 12 (или 6), за да се умножи количеството и раздели цената на броя в стека.
   - Ако raw_qty вече е в единични бройки (напр. 10 бр. при Лото /X 24/ или 24 бр. при Фит Спо) и unit_price_no_vat е цената за 1 бройка, остави pieces_per_pack = 1!
5. Запиши net_line_total точно от колоната 'Стойност' / 'Сума' на реда, за математическа проверка."""

    doc_part = types.Part.from_bytes(data=proc_bytes, mime_type=proc_mime)
    extracted, used_model = call_gemini_structured(
        client,
        [doc_part, extract_prompt],
        ExtractedInvoice,
        primary_model="gemini-3.1-flash-lite"
    )

    # Математическа самопроверка и подготовка на редовете
    cleaned_rows = []
    for idx, r in enumerate(extracted.rows, start=1):
        row_no = r.invoice_row_no if r.invoice_row_no > 0 else idx
        qty = float(r.raw_qty)
        pack = max(1, int(r.pieces_per_pack or 1))
        price = float(r.unit_price_no_vat)
        line_total = float(r.net_line_total or 0.0)

        if r.is_bonus_zero or (line_total == 0.0 and qty > 0 and "100" in str(r.raw_name)):
            price = 0.0

        if pack > 1:
            # Проверка дали вече цената е за 1 бр. или за цял стек
            if line_total > 0 and abs((qty * price) - line_total) < 0.05:
                # raw_qty * price == line_total -> цената е за 1 стек, делим на pack и умножаваме qty по pack
                qty = round(qty * pack, 3)
                price = round(price / pack, 4)
            elif line_total > 0 and abs(((qty / pack) * price) - line_total) < 0.05:
                pass
            else:
                qty = round(qty * pack, 3)
                if price > 0:
                    price = round(price / pack, 4)
        else:
            # Проверка при междинни колони (Партида / Срок на годност), ако количеството е изместено от съседен ред
            if line_total > 0 and price > 0 and qty > 0:
                calc_total = qty * price
                if abs(calc_total - line_total) > max(0.15, 0.05 * line_total):
                    inferred_qty = round(line_total / price)
                    if inferred_qty > 0 and abs((inferred_qty * price) - line_total) < max(0.10, 0.02 * line_total):
                        qty = float(inferred_qty)

        cleaned_rows.append({
            "row_no": row_no,
            "raw_name": r.raw_name.strip(),
            "barcode": (r.barcode or "").strip(),
            "qty": qty,
            "price_no_vat": round(price, 4)
        })

    # Бързо свързване по баркод + умни кандидати за Gemini
    barcode_map = {}
    for nr in nomen_df.itertuples():
        if nr.barcode and len(nr.barcode) >= 6:
            barcode_map[nr.barcode] = nr.art_no

    unmatched_items = []
    pre_matched = {}
    for item in cleaned_rows:
        if item["barcode"] and item["barcode"] in barcode_map:
            pre_matched[item["row_no"]] = barcode_map[item["barcode"]]
        else:
            unmatched_items.append(item)

    if unmatched_items:
        candidates_str = get_top_candidates([x["raw_name"] for x in unmatched_items], nomen_df, max_total=110)
        items_list_str = "\n".join(f"Ред {x['row_no']}: {x['raw_name']}" for x in unmatched_items)

        match_prompt = f"""Свържи всеки ред от фактурата с най-точния Арт № от предоставената номенклатура.

СПЕЦИАЛНИ ПРАВИЛА ОТ ПОТРЕБИТЕЛЯ (СПАЗВАЙ ГИ С АБСОЛЮТЕН ПРИОРИТЕТ):
{rules_text}

ВАЖНИ ПРАВИЛА ЗА РАЗПОЗНАВАНЕ:
1. ТОЧЕН ГРАМАЖ И ОБЕМ: Винаги спазвай милилитрите и грамажа (напр. 0.5л = 500мл, а не 700мл или 200мл; 250мл = 250мл, а не 500мл; 120гр = 120гр, а не 250гр).
2. ЧИСТИ СРЕЩУ ОВКУСЕНИ: Чиста водка/бира/напитка НЕ се свързва с овкусена (напр. 'ВОДКА ФЛИРТ 0.5л' -> чиста Водка Флирт 500мл, никога зелена ябълка 200мл).
3. КАТЕГОРИИ: Никога не свързвай храни/вафли/бисквити със списания, вестници, цигари или препарати. Солени бисквити (напр. Чизи / Юлкер) не се свързват с шоколад.
4. ТРАНСЛИТЕРАЦИЯ И СЪКРАЩЕНИЯ:
   - ХЕЛЛ 250 МЛ -> Енергийна напитка Хел 250мл
   - КСИКСО СТУДЕН ЧАЙ 250 МЛ -> Хихо 250мл
   - АЙС КОФИ 250 МЛ -> Хел Кафе 250мл
   - Б-С ЧЕРНОМОРЕЦ 120гр -> Бисквити Черноморец 120гр
   - ВА Б.ЕМИ 180гр -> Еми Млечен Крем 200гр
   - ВА Б.ЛОКУМКИ 150гр -> Суит + Локумки 150гр
   - ЕТА СОЛЕТИ ПУКАЩИ -> Солети Ети пукащи
   - ЛИНЦЕР ТЕЧ.ШОКОЛАД 50гр -> Линцер Жилиани 50гр
   - МОНСТЪР -> Monster, ФЮЗТИЙ -> Fuzetea, ЛОТО -> Lotto, ЧИЗИ -> Chizi/Cheezy
   - Кафе Бианчи 1кг -> Арт № 1
   - Mizo barista / Мляко 1л -> Арт № 4
5. Ако няма подходящ артикул, върни null.

НОМЕНКЛАТУРА (Арт №: Име):
{candidates_str}

АРТИКУЛИ ЗА СВЪРЗВАНЕ:
{items_list_str}"""

        match_res, _ = call_gemini_structured(
            client,
            [match_prompt],
            MatchResponse,
            primary_model="gemini-3.1-flash-lite"
        )
        for m in match_res.matches:
            if m.art_no:
                pre_matched[m.invoice_row_no] = str(m.art_no).strip()

    nomen_lookup = dict(zip(nomen_df["art_no"], nomen_df["name"]))

    final_rows = []
    for idx, item in enumerate(cleaned_rows, start=1):
        art_no = pre_matched.get(item["row_no"], "")
        if art_no not in nomen_lookup:
            art_no = ""
        art_name = nomen_lookup.get(art_no, "")

        art_no, art_name, adj_qty, adj_price = apply_custom_pack_rules(
            art_no, art_name, item["raw_name"], item["qty"], item["price_no_vat"], nomen_df
        )

        price_with_vat = round(adj_price * 1.20, 4) if adj_price > 0 else 0.0
        final_rows.append({
            "№": idx,
            "Артикул": art_name,
            "Количество": adj_qty,
            "Доставна цена с ДДС": price_with_vat,
            "Доставна цена без ДДС": adj_price,
            "Артикулен номер": art_no,
            "_Проверка": item["raw_name"]
        })

    return {
        "file_name": file_name,
        "supplier_name": extracted.supplier_name,
        "supplier_eik": extracted.supplier_eik,
        "invoice_number": extracted.invoice_number,
        "currency": extracted.currency,
        "model": used_model,
        "df": pd.DataFrame(final_rows)
    }


def build_export_excel(df: pd.DataFrame) -> bytes:
    out = pd.DataFrame()
    out["Артикул"] = df["Артикул"]
    out["Количество"] = df["Количество"]
    out["Доставна цена с ДДС"] = df["Доставна цена с ДДС"]
    out["Доставна цена без ДДС"] = df["Доставна цена без ДДС"]
    out["Артикулен номер"] = df["Артикулен номер"]
    out["Баркод"] = ""
    out["Мярка"] = "бр."
    out["Отстъпка %"] = 0
    out["ДДС %"] = 20
    out["Партида"] = ""
    out["Срок на годност"] = ""
    out["Забележка"] = df["_Проверка"]

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        out.to_excel(writer, index=False, sheet_name="Import")
    return buf.getvalue()


def send_invoice_to_icash(client, doc: dict, df: pd.DataFrame, supplier_id: int) -> tuple[bool, str]:
    valid_df = df[df["Артикулен номер"].astype(str).str.strip() != ""].copy()
    if valid_df.empty:
        return False, "Няма редове с попълнен Артикулен номер."

    items_payload = []
    for r in valid_df.itertuples():
        art_id = str(getattr(r, "Артикулен номер")).strip()
        qty = float(getattr(r, "Количество"))
        price_no_vat = float(getattr(r, "Доставна цена без ДДС"))
        items_payload.append({
            "art_no": art_id,
            "qty": qty,
            "price": price_no_vat
        })

    try:
        res = client.create_delivery_draft(
            supplier_id=supplier_id,
            invoice_number=doc.get("invoice_number", ""),
            items=items_payload
        )
        return True, str(res)
    except Exception as e:
        return False, str(e)


# --- SESSION STATE ---
if "rules_text" not in st.session_state:
    st.session_state.rules_text = load_rules()
if "processed_docs" not in st.session_state:
    st.session_state.processed_docs = []
if "icash_client" not in st.session_state:
    st.session_state.icash_client = None
if "icash_suppliers" not in st.session_state:
    st.session_state.icash_suppliers = []

api_key = get_secret("GEMINI_API_KEY")

# --- SIDEBAR ---
with st.sidebar:
    if api_key:
        st.caption("Google Gemini API Key: Активен ✅")
    else:
        st.error("Липсва GEMINI_API_KEY в Secrets!")

    st.header("1. Номенклатура")
    uploaded_nomen = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    nomen_df = load_nomenclature(uploaded_nomen)
    if not nomen_df.empty:
        st.info(f"Използва се локален `{NOMENCLATURE_FILE}` ({len(nomen_df)} артикула)")
    else:
        st.warning("Няма заредена номенклатура.")

    st.header("2. Специални правила (Памет)")
    edited_rules = st.text_area(
        "Правила за съответствия и изключения:",
        value=st.session_state.rules_text,
        height=180
    )
    if st.button("Запази правилата завинаги", use_container_width=True):
        st.session_state.rules_text = edited_rules
        ok, msg = save_rules_to_github(edited_rules)
        if ok:
            st.success(msg)
        else:
            st.error(msg)

    st.download_button(
        "Изтегли обновения rules.txt",
        data=st.session_state.rules_text.encode("utf-8"),
        file_name="rules.txt",
        mime="text/plain",
        use_container_width=True
    )

    st.header("3. Връзка с I-CASH (Чернова)")
    icash_url = st.text_input("I-CASH API URL", value="https://v4.icash.bg/clientapi/v1")
    if st.button("Свържи се с I-CASH", use_container_width=True):
        if ICashClient is None:
            st.error("Липсва модул icash_api.py")
        else:
            try:
                ic_api_key = get_secret("ICASH_API_KEY")
                ic_secret = get_secret("ICASH_SECRET_KEY")
                ic_stock = int(get_secret("ICASH_STOCK_ID", "20956"))
                ic_user = int(get_secret("ICASH_USER_ID", "2"))
                client = ICashClient(ic_api_key, ic_secret, ic_stock, ic_user, base_url=icash_url)
                suppliers = client.get_suppliers()
                st.session_state.icash_client = client
                st.session_state.icash_suppliers = suppliers
                st.success(f"Успешна връзка с I-CASH! ({len(suppliers)} доставчика)")
            except Exception as e:
                st.error(f"Грешка при вход: {e}")

    if st.session_state.icash_client is not None:
        st.success("Свързан с I-CASH ✅")

# --- MAIN AREA ---
st.title("Автоматичен импорт на фактури")

uploaded_files = st.file_uploader(
    "Качете снимки или PDF на фактури (може и няколко наведнъж)",
    type=["png", "jpg", "jpeg", "webp", "pdf"],
    accept_multiple_files=True
)

if st.button("Генерирай файлове за импорт", type="primary"):
    if not uploaded_files:
        st.warning("Моля, качете поне една снимка или PDF на фактура.")
    elif not api_key:
        st.error("Моля, добавете GEMINI_API_KEY в Secrets.")
    elif nomen_df.empty:
        st.error("Моля, заредете номенклатура.")
    else:
        total_files = len(uploaded_files)
        progress_bar = st.progress(0)
        status_text = st.empty()
        status_text.text(f"Паралелна обработка на {total_files} документа...")

        results_by_idx = [None] * total_files
        errors_list = []

        # Паралелна обработка на всички качени снимки едновременно за максимална скорост
        max_workers = min(5, total_files)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_idx = {}
            for idx, f in enumerate(uploaded_files):
                f_bytes = f.getvalue()
                f_mime = f.type or "image/jpeg"
                fut = executor.submit(
                    process_single_document,
                    f.name,
                    f_bytes,
                    f_mime,
                    api_key,
                    nomen_df,
                    st.session_state.rules_text
                )
                future_to_idx[fut] = (idx, f.name)

            completed_count = 0
            for fut in as_completed(future_to_idx):
                idx, fname = future_to_idx[fut]
                completed_count += 1
                progress_bar.progress(completed_count / total_files)
                status_text.text(f"Готови {completed_count} от {total_files} документа...")
                try:
                    results_by_idx[idx] = fut.result()
                except Exception as e:
                    errors_list.append((fname, str(e)))

        st.session_state.processed_docs = [r for r in results_by_idx if r is not None]
        status_text.empty()
        progress_bar.empty()

        for fname, err in errors_list:
            st.error(f"Грешка при обработка на {fname}: {err}")

# --- DISPLAY PROCESSED DOCUMENTS ---
if st.session_state.processed_docs:
    nomen_options = [f"{r.art_no} - {r.name}" for r in nomen_df.itertuples()]
    nomen_opt_to_pair = {f"{r.art_no} - {r.name}": (r.art_no, r.name) for r in nomen_df.itertuples()}

    selected_suppliers_for_batch = {}

    for doc_idx, doc in enumerate(st.session_state.processed_docs):
        st.divider()
        inv_no = doc.get("invoice_number") or "Без номер"
        st.subheader(f"Документ {doc_idx + 1}/{len(st.session_state.processed_docs)}: Фактура No {inv_no} ({doc['file_name']})")
        st.caption(
            f"Валута: {doc.get('currency', 'EUR')} | Модел: {doc.get('model', '')} | "
            f"Разчетен доставчик: {doc.get('supplier_name', '')} | ЕИК: {doc.get('supplier_eik', '')}"
        )

        df = doc["df"]

        with st.expander("▾ Бързо търсене в номенклатурата и запомняне занапред:", expanded=True):
            c1, c2, c3 = st.columns([4, 4, 2])
            row_labels = [f"Ред {r['№']}: {r['_Проверка']}" for _, r in df.iterrows()]
            sel_row_label = c1.selectbox(
                "1. Избери ред от фактурата:",
                options=row_labels,
                key=f"sel_row_{doc_idx}"
            )
            sel_nomen_opt = c2.selectbox(
                "2. Търси по име или Арт No:",
                options=[""] + nomen_options,
                key=f"sel_nomen_{doc_idx}"
            )
            c3.write("")
            c3.write("")
            if c3.button("Приложи и запомни", key=f"apply_rule_{doc_idx}", use_container_width=True):
                if sel_row_label and sel_nomen_opt:
                    row_num = int(sel_row_label.split(":")[0].replace("Ред", "").strip())
                    chosen_art_no, chosen_art_name = nomen_opt_to_pair[sel_nomen_opt]
                    mask = df["№"] == row_num
                    raw_txt = df.loc[mask, "_Проверка"].values[0]
                    cur_qty = float(df.loc[mask, "Количество"].values[0])
                    cur_price = float(df.loc[mask, "Доставна цена без ДДС"].values[0])

                    chosen_art_no, chosen_art_name, new_qty, new_price = apply_custom_pack_rules(
                        chosen_art_no, chosen_art_name, raw_txt, cur_qty, cur_price, nomen_df
                    )
                    df.loc[mask, "Артикул"] = chosen_art_name
                    df.loc[mask, "Артикулен номер"] = chosen_art_no
                    df.loc[mask, "Количество"] = new_qty
                    df.loc[mask, "Доставна цена без ДДС"] = new_price
                    df.loc[mask, "Доставна цена с ДДС"] = round(new_price * 1.20, 4) if new_price > 0 else 0.0
                    st.session_state.processed_docs[doc_idx]["df"] = df

                    new_rule_line = f"- {raw_txt} -> Арт № {chosen_art_no} ({chosen_art_name})"
                    if new_rule_line not in st.session_state.rules_text:
                        updated_rules = (st.session_state.rules_text.rstrip() + "\n" + new_rule_line).strip()
                        st.session_state.rules_text = updated_rules
                        ok, msg = save_rules_to_github(updated_rules)
                        if ok:
                            st.success(f"Приложено и {msg}")
                        else:
                            st.warning(f"Приложено локално, но {msg}")
                    st.rerun()

        table_height = (len(df) + 1) * 35 + 12
        edited_df = st.data_editor(
            df,
            hide_index=True,
            use_container_width=True,
            height=table_height,
            disabled=["№"],
            key=f"editor_{doc_idx}"
        )
        st.session_state.processed_docs[doc_idx]["df"] = edited_df

        col_dl, col_ic = st.columns([3, 5])
        excel_bytes = build_export_excel(edited_df)
        clean_inv = re.sub(r"[^0-9A-Za-z_-]", "", str(inv_no)) or f"doc_{doc_idx+1}"
        col_dl.download_button(
            f"Изтегли import_{clean_inv}.xlsx",
            data=excel_bytes,
            file_name=f"import_{clean_inv}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dl_{doc_idx}"
        )

        if st.session_state.icash_client is not None and st.session_state.icash_suppliers:
            sup_list = st.session_state.icash_suppliers
            sup_labels = [f"{s['name']} (ID: {s['id']}, ЕИК: {s.get('eik', '')})" for s in sup_list]
            default_sup_idx = 0
            det_eik = str(doc.get("supplier_eik", "")).strip()
            det_name = str(doc.get("supplier_name", "")).lower().strip()

            for i, s in enumerate(sup_list):
                if det_eik and det_eik == str(s.get("eik", "")).strip():
                    default_sup_idx = i
                    break
                if det_name and len(det_name) >= 4 and det_name[:6] in str(s.get("name", "")).lower():
                    default_sup_idx = i

            s_col1, s_col2 = col_ic.columns([4, 2])
            chosen_sup_label = s_col1.selectbox(
                "Доставчик в I-CASH:",
                options=sup_labels,
                index=default_sup_idx,
                key=f"sup_sel_{doc_idx}"
            )
            chosen_sup_id = sup_list[sup_labels.index(chosen_sup_label)]["id"]
            selected_suppliers_for_batch[doc_idx] = chosen_sup_id

            s_col2.write("")
            s_col2.write("")
            if s_col2.button("Запиши чернова", key=f"send_icash_{doc_idx}", use_container_width=True):
                with st.spinner("Записване в I-CASH..."):
                    ok, msg = send_invoice_to_icash(st.session_state.icash_client, doc, edited_df, chosen_sup_id)
                    if ok:
                        st.success(f"Успешно записана чернова! {msg}")
                    else:
                        st.error(f"Грешка: {msg}")

    # Масово записване на всички качени фактури като отделни чернови с 1 клик
    if len(st.session_state.processed_docs) >= 2 and st.session_state.icash_client is not None:
        st.divider()
        total_docs = len(st.session_state.processed_docs)
        if st.button(
            f"Запиши ВСИЧКИ {total_docs} фактури като отделни ЧЕРНОВИ в I-CASH",
            type="primary",
            use_container_width=True
        ):
            with st.spinner(f"Създаване на {total_docs} отделни чернови в I-CASH..."):
                for doc_idx, doc in enumerate(st.session_state.processed_docs):
                    sup_id = selected_suppliers_for_batch.get(doc_idx)
                    if sup_id is None and st.session_state.icash_suppliers:
                        sup_id = st.session_state.icash_suppliers[0]["id"]
                    ok, msg = send_invoice_to_icash(
                        st.session_state.icash_client,
                        doc,
                        doc["df"],
                        sup_id
                    )
                    inv_label = doc.get("invoice_number") or doc["file_name"]
                    if ok:
                        st.success(f"Документ {doc_idx + 1} (Фактура {inv_label}): {msg}")
                    else:
                        st.error(f"Документ {doc_idx + 1} (Фактура {inv_label}): {msg}")
