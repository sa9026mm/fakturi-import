import os
import io
import re
import json
import time
import base64
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
import pandas as pd
import streamlit as st
from PIL import Image
from pydantic import BaseModel, Field
from typing import List, Optional
from google import genai
from google.genai import types

try:
    from icash_api import ICashClient
except ImportError:
    ICashClient = None

st.set_page_config(
    page_title="Импорт на фактури -> I-CASH",
    page_icon="🧾",
    layout="wide",
    initial_sidebar_state="expanded"
)

# ---------------------------------------------------------
# 1. ИНИЦИАЛИЗАЦИЯ НА КЛЮЧОВЕ И ВРЪЗКА С GITHUB
# ---------------------------------------------------------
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

DEFAULT_RULES = """- Всички разфасовки 3л на Шато Карнобат влизат под Арт № 10.
- Всички сортове Вино Сайкъл 750мл влизат под Арт № 18.
- Трапезна вода Сердика липсва в номенклатурата -> остави Арт № празен."""

def load_rules_from_disk() -> str:
    if os.path.exists("rules.txt"):
        try:
            with open("rules.txt", "r", encoding="utf-8") as f:
                txt = f.read().strip()
                if txt:
                    return txt
        except Exception:
            pass
    return DEFAULT_RULES

def save_rules_to_github(rules_text: str) -> tuple[bool, str]:
    try:
        with open("rules.txt", "w", encoding="utf-8") as f:
            f.write(rules_text.strip() + "\n")
    except Exception as e:
        return False, f"Локална грешка при запис: {e}"

    if not GITHUB_TOKEN:
        return False, "Липсва GITHUB_TOKEN в Secrets (записано само временно)."

    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/rules.txt"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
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
            return False, f"Грешка при четене от GitHub: HTTP {e.code}"
    except Exception as e:
        return False, f"Мрежова грешка към GitHub: {e}"

    payload = {
        "message": "Auto-update rules.txt from Streamlit app",
        "content": base64.b64encode((rules_text.strip() + "\n").encode("utf-8")).decode("utf-8"),
        "branch": "main"
    }
    if sha:
        payload["sha"] = sha

    try:
        req_put = urllib.request.Request(
            api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="PUT"
        )
        with urllib.request.urlopen(req_put, timeout=12) as resp_put:
            if resp_put.status in (200, 201):
                return True, "Запазено завинаги в GitHub!"
            return False, f"Неочакван статус от GitHub: {resp_put.status}"
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")
        return False, f"Грешка при запис в GitHub: HTTP {e.code} {err_body[:120]}"
    except Exception as e:
        return False, f"Грешка при връзка с GitHub: {e}"

if "rules_text" not in st.session_state:
    st.session_state["rules_text"] = load_rules_from_disk()
if "processed_docs" not in st.session_state:
    st.session_state["processed_docs"] = []
if "icash_client" not in st.session_state:
    st.session_state["icash_client"] = None
if "icash_partners" not in st.session_state:
    st.session_state["icash_partners"] = []

# ---------------------------------------------------------
# 2. НОРМАЛИЗАЦИЯ, ТРАНСЛИТЕРАЦИЯ И ТЪРСЕНЕ В НОМЕНКЛАТУРА
# ---------------------------------------------------------
CYR_TO_LAT = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ж': 'zh',
    'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n',
    'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u', 'ф': 'f',
    'х': 'h', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'sht', 'ъ': 'a', 'ь': 'y',
    'ю': 'yu', 'я': 'ya'
}

BRAND_SYNONYMS = {
    "бейк ролс": "bake rolls",
    "севън дейс": "7 days 7days",
    "барни": "barni",
    "тук": "tuc",
    "милка": "milka",
    "орео": "oreo",
    "сникърс": "snickers",
    "марс": "mars",
    "туикс": "twix",
    "баунти": "bounty",
    "кит кат": "kitkat kit kat",
    "нескафе": "nescafe",
    "якобс": "jacobs",
    "липтон": "lipton",
    "нести": "nestea",
    "фюзтий": "fuzetea fuze tea",
    "монстър": "monster",
    "хелл": "hell хел",
    "хел": "hell хел",
    "ксиксо": "xixo хихо",
    "хихо": "xixo хихо",
    "айс кофи": "ice coffee хел кафе",
    "ариана": "ariana",
    "загорка": "zagorka",
    "шуменско": "shumensko",
    "пиринско": "pirinsko",
    "старопрамен": "staropramen",
    "хайнекен": "heineken",
    "девин": "devin",
    "банкя": "bankya",
    "велинград": "velingrad",
    "горна баня": "gorna banya",
    "пепси": "pepsi",
    "миринда": "mirinda",
    "кока кола": "coca cola",
    "фанта": "fanta",
    "спрайт": "sprite",
    "швепс": "schweppes",
    "ббб": "bbb",
    "лото": "lotto",
    "чизи": "chizi cheezy",
    "юлкер": "ulker",
    "лоакер": "loacker",
    "лаваца": "lavazza",
    "мизо": "mizo",
    "бианчи": "bianchi",
    "чио": "chio",
    "лейс": "lays lay's",
    "фитспо": "fitspo fit spo",
    "фит спо": "fitspo fit spo",
}

def clean_supplier_prefix(name: str) -> str:
    s = str(name or "").strip()
    s = re.sub(r"^\d{5,7}\s+", "", s)
    s = re.sub(r"/\s*\d+\s*$", "", s)
    s = re.sub(r"\(\s*\d+\s*/\s*[кk]\s*\)", "", s, flags=re.IGNORECASE)
    replacements = [
        (r"\bВА\s+Б\.ЕМИ\b", "Еми Млечен Крем"),
        (r"\bВА\s+Б\.ЛОКУМКИ\b", "Суит Локумки"),
        (r"\bВ-ЛА\b", "Вафла"),
        (r"\bВ\.НАЯ\b", "Вафла Ная"),
        (r"\bПР\b", "Престиж"),
        (r"\bБ-С\b", "Бисквити"),
        (r"\bТЕЧ\.ШОКОЛАД\b", "Течен шоколад"),
        (r"\bКЪМ\.\b", "Шоколад"),
        (r"\bШ-Д\b", "Шоколад"),
        (r"\bБ-ТИ\b", "Бисквити"),
        (r"\bБ-КИ\b", "Бисквити"),
        (r"\bКР-Н\b", "Кроасан"),
        (r"\bВАФ\.\b", "Вафла"),
        (r"\bМИН\.ВОДА\b", "Минерална вода"),
    ]
    for pat, rep in replacements:
        s = re.sub(pat, rep, s, flags=re.IGNORECASE)
    return s.strip()

def normalize_text(text: str) -> str:
    t = clean_supplier_prefix(text).lower()
    for bg, en in BRAND_SYNONYMS.items():
        if bg in t:
            t = t + " " + en
    t = t.replace("0.75л", "750мл").replace("0.75 л", "750мл").replace("0.750", "750мл")
    t = t.replace("0.7л", "700мл").replace("0.7 л", "700мл").replace("0.700", "700мл")
    t = t.replace("0.5л", "500мл").replace("0.5 л", "500мл").replace("0.500", "500мл")
    t = t.replace("0.33л", "330мл").replace("0.33 л", "330мл").replace("0.330", "330мл")
    t = t.replace("0.25л", "250мл").replace("0.25 л", "250мл").replace("0.250", "250мл")
    t = t.replace("1.5л", "1500мл").replace("1.5 л", "1500мл").replace("1.500", "1500мл")
    t = t.replace("1.25л", "1250мл").replace("1.25 л", "1250мл").replace("1.250", "1250мл")
    t = t.replace("1.2л", "1200мл").replace("1.2 л", "1200мл").replace("1.20", "1200мл")
    t = t.replace("1.0л", "1000мл 1л").replace("1 л.", "1000мл 1л").replace("1л", "1000мл 1л")
    t = t.replace("2.0л", "2000мл 2л").replace("2 л", "2000мл 2л").replace("2.00 л", "2000мл 2л")
    latin = "".join(CYR_TO_LAT.get(ch, ch) for ch in t)
    combined = f"{t} {latin}"
    combined = re.sub(r"[^a-zа-я0-9]+", " ", combined)
    return combined.strip()

def load_nomenclature_df(uploaded_file=None) -> pd.DataFrame:
    df = None
    if uploaded_file is not None:
        name = uploaded_file.name.lower()
        if name.endswith(".csv"):
            df = pd.read_csv(uploaded_file)
        else:
            df = pd.read_excel(uploaded_file)
    else:
        for fname in ["nomenklatura.xlsx", "nomenklatura.xls", "nomenklatura.csv"]:
            if os.path.exists(fname):
                if fname.endswith(".csv"):
                    df = pd.read_csv(fname)
                else:
                    df = pd.read_excel(fname)
                break
    if df is None or df.empty:
        return pd.DataFrame(columns=["art_no", "name", "norm"])

    cols = list(df.columns)
    code_col = cols[0]
    name_col = cols[1] if len(cols) > 1 else cols[0]
    for c in cols:
        cl = str(c).lower()
        if any(k in cl for k in ["код", "арт", "номер", "code", "id", "sku"]):
            code_col = c
            break
    for c in cols:
        cl = str(c).lower()
        if c != code_col and any(k in cl for k in ["име", "наименование", "артикул", "стока", "name", "title"]):
            name_col = c
            break

    res = pd.DataFrame()
    res["art_no"] = df[code_col].astype(str).str.replace(r"\.0$", "", regex=True).str.strip()
    res["name"] = df[name_col].astype(str).str.strip()
    res = res[res["art_no"].notna() & (res["art_no"] != "") & (res["art_no"] != "nan")]
    res = res[res["name"].notna() & (res["name"] != "") & (res["name"] != "nan")]
    res = res.drop_duplicates(subset=["art_no"]).reset_index(drop=True)
    res["norm"] = res["name"].apply(normalize_text)
    return res

def get_top_candidates(doc_items: List[str], nom_df: pd.DataFrame, top_k: int = 85) -> List[tuple[str, str]]:
    if nom_df.empty:
        return []
    doc_tokens = set()
    for item in doc_items:
        for tok in normalize_text(item).split():
            if len(tok) >= 2:
                doc_tokens.add(tok)

    scores = []
    for row in nom_df.itertuples(index=False):
        n_tokens = set(row.norm.split())
        overlap = len(doc_tokens & n_tokens)
        partial = 0
        for dt in doc_tokens:
            if len(dt) >= 4 and any(dt in nt or nt in dt for nt in n_tokens if len(nt) >= 4):
                partial += 0.5
        total_score = overlap * 2.0 + partial
        if total_score > 0:
            scores.append((total_score, row.art_no, row.name))

    scores.sort(key=lambda x: x[0], reverse=True)
    selected = [(art, name) for _, art, name in scores[:top_k]]

    essential_ids = {"1", "4", "10", "18"}
    existing = {a for a, _ in selected}
    for eid in essential_ids - existing:
        match = nom_df[nom_df["art_no"] == eid]
        if not match.empty:
            selected.append((eid, match.iloc[0]["name"]))

    return selected

# ---------------------------------------------------------
# 3. СПЕЦИАЛНИ ПРАВИЛА ЗА РАЗФАСОВКИ (БИАНЧИ, МЛЯКО, ДОЗИ, МЕД, СМЕТАНА)
# ---------------------------------------------------------
def apply_special_pack_rules(raw_name: str, art_no: Optional[str], nom_name: str, qty: float, unit_price_no_vat: float) -> tuple[Optional[str], str, float, float]:
    txt = f"{raw_name} {nom_name}".lower()
    art_str = str(art_no).strip() if art_no else ""

    # 1. Кафе Бианчи 1кг -> 140 бр. под Арт № 1
    if ("бианчи" in txt or "bianchi" in txt) and any(k in txt for k in ["1кг", "1 кг", "1.0кг", "1.0 кг", "1000г", "1000 г", "1000гр", "1000 гр"]) or art_str == "1":
        if any(k in txt for k in ["1кг", "1 кг", "1.0кг", "1.0 кг", "1000г", "1000 г", "1000гр", "1000 гр"]) and qty < 50:
            qty = round(qty * 140, 4)
            unit_price_no_vat = round(unit_price_no_vat / 140, 6) if unit_price_no_vat > 0 else 0.0
        art_str = "1"
        if not nom_name:
            nom_name = "Кафе Бианчи"

    # 2. Мляко 1л / Mizo barista 1л -> 20 бр. под Арт № 4
    elif (("mizo" in txt or "мизо" in txt or "мляко" in txt or "milk" in txt) and any(k in txt for k in ["1л", "1 л", "1.0л", "1.0 л", "1000мл", "1000 мл"])) or art_str == "4":
        if any(k in txt for k in ["1л", "1 л", "1.0л", "1.0 л", "1000мл", "1000 мл"]) and qty < 150:
            qty = round(qty * 20, 4)
            unit_price_no_vat = round(unit_price_no_vat / 20, 6) if unit_price_no_vat > 0 else 0.0
        art_str = "4"
        if not nom_name:
            nom_name = "Мляко 50мл"

    # 3. Кафе Лаваца дози 100 бр. -> умножи по 100
    elif ("лаваца" in txt or "lavazza" in txt) and ("доз" in txt or "dose" in txt or "100" in raw_name.lower()):
        if "100" in raw_name.lower() and qty < 50:
            qty = round(qty * 100, 4)
            unit_price_no_vat = round(unit_price_no_vat / 100, 6) if unit_price_no_vat > 0 else 0.0

    # 4. Мед 30 бр. -> умножи по 30
    elif "мед" in raw_name.lower() and "30" in raw_name.lower():
        if qty < 25:
            qty = round(qty * 30, 4)
            unit_price_no_vat = round(unit_price_no_vat / 30, 6) if unit_price_no_vat > 0 else 0.0

    # 5. Сметана айриш 10 бр. -> умножи по 10
    elif ("сметана" in raw_name.lower() and ("айриш" in raw_name.lower() or "irish" in raw_name.lower() or "митрам" in raw_name.lower())) and "10" in raw_name.lower():
        if qty < 50:
            qty = round(qty * 10, 4)
            unit_price_no_vat = round(unit_price_no_vat / 10, 6) if unit_price_no_vat > 0 else 0.0

    return (art_str if art_str else None), nom_name, qty, unit_price_no_vat

# ---------------------------------------------------------
# 4. PYDANTIC СХЕМИ ЗА GEMINI (С БОЛТ ЗА 100% ОТСТЪПКА И БОНУС РЕДОВЕ)
# ---------------------------------------------------------
class ExtractedRow(BaseModel):
    row_no: int = Field(description="Пореден номер на реда от фактурата (1, 2, 3...)")
    raw_name: str = Field(description="Точното наименование на стоката от фактурата")
    raw_qty: float = Field(description="Количеството от колона Количество/Брой на фактурата (напр. 2, 10, 5)")
    pieces_per_pack: int = Field(
        default=1,
        description="Само ако колона Количество е в КАШОНИ/СТЕКОВЕ и цената в колона Ед. цена е за ЦЕЛИЯ кашон (напр. Кока-Кола 1 стек = 11.50 EUR за 12 бр.), запиши 12. Ако цената вече е за 1 бройка (напр. Чио Чипс 2 бр. по 1.247 EUR, дори да пише (10/k) в името), запиши 1!"
    )
    unit_price_no_vat: float = Field(
        description="Единична цена БЕЗ ДДС след всички отстъпки. ВАЖНО: Ако редът е бонус/подарък, има 100% отстъпка (в колона Отст.% пише 100 или 100.00, или под него има ред '100% Търг. Отстъпка', или в колона Сума/Стойност пише 0.00), ЗАДЪЛЖИТЕЛНО върни 0.0!"
    )
    line_total_no_vat: float = Field(
        default=0.0,
        description="Крайната нетна сума/стойност на реда без ДДС от последната колона Сума/Стойност (0.0 при бонус или 100% отстъпка)."
    )
    is_bonus_or_100_discount: bool = Field(
        default=False,
        description="True само ако артикулът е бонус/подарък, има 100% отстъпка или крайната му сума на реда е 0.00."
    )

class ExtractedInvoice(BaseModel):
    invoice_number: str = Field(default="", description="Номер на фактурата/документа")
    supplier_name: str = Field(default="", description="Име на фирмата ДОСТАВЧИК/ИЗДАТЕЛ (НИКОГА купувача СТЕО 17 ЕООД)")
    supplier_eik: str = Field(default="", description="ЕИК/БУЛСТАТ на доставчика (НИКОГА 205840843)")
    currency: str = Field(default="BGN", description="Валута на фактурата: BGN или EUR")
    rows: List[ExtractedRow]

class MatchedItem(BaseModel):
    row_no: int
    art_no: Optional[str] = Field(default=None, description="Точният Арт № от предоставения списък или null ако няма съвпадение")

class MatchedInvoice(BaseModel):
    matches: List[MatchedItem]

# ---------------------------------------------------------
# 5. ОБРАБОТКА НА ЕДНА ФАКТУРА (БЪРЗ + ПРЕЦИЗЕН РЕЖИМ)
# ---------------------------------------------------------
def prepare_image_bytes(file_bytes: bytes, filename: str) -> tuple[bytes, str]:
    if filename.lower().endswith(".pdf"):
        return file_bytes, "application/pdf"
    img = Image.open(io.BytesIO(file_bytes))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    max_dim = 1450
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=86)
    return buf.getvalue(), "image/jpeg"

def call_gemini_with_fallback(client: genai.Client, contents, schema, temperature: float = 0.0):
    models_to_try = ["gemini-3.1-flash-lite", "gemini-3-flash-preview"]
    last_err = None
    for idx, model_name in enumerate(models_to_try):
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=schema,
                    temperature=temperature,
                ),
            )
            if resp and resp.text:
                return resp.text, model_name
        except Exception as e:
            last_err = e
            err_s = str(e)
            if "429" in err_s or "RESOURCE_EXHAUSTED" in err_s:
                time.sleep(2.5 * (idx + 1))
            else:
                time.sleep(0.5)
    raise RuntimeError(f"Грешка от Gemini API: {last_err}")

def process_single_document(file_name: str, file_bytes: bytes, nom_df: pd.DataFrame, rules_text: str) -> dict:
    client = genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(api_version="v1alpha")
    )
    media_bytes, mime_type = prepare_image_bytes(file_bytes, file_name)

    extract_prompt = """Извлечи ВСИЧКИ номерирани стокови редове от тази фактура/стокова разписка поред (от 1 до последния ред преди общата сума).
КРИТИЧНИ ПРАВИЛА:
1. ДОСТАВЧИК: Извлечи фирмата ИЗДАТЕЛ/ДОСТАВЧИК. НИКОГА не взимай получателя 'СТЕО 17 ЕООД' или ЕИК '205840843'.
2. БОНУС РЕДОВЕ И 100% ОТСТЪПКА (МНОГО ВАЖНО):
   - Ако на реда в колона 'Отст.%' / 'Арт. отст %' пише 100 или 100.00, или в колона 'Сума' / 'Стойност' пише 0.00, или веднага под реда има ред '100% Търг. Отстъпка' с отрицателна сума:
     -> Задай `is_bonus_or_100_discount = true`, `unit_price_no_vat = 0.0` и `line_total_no_vat = 0.0`!
     -> НИКОГА не копирай цената от съседния ред върху бонус ред!
     -> НИКОГА не добавяй самия ред '100% Търг. Отстъпка' като отделен артикул!
3. КАШОНИ/СТЕКОВЕ СРЕЩУ БРОЙКИ:
   - Ако в името пише '(10/k)' или '(20/k)', но на фактурата е фактурирано на БРОЙКИ (напр. Чио Чипс: К-во = 2, Ед. цена = 1.247, Сума = 2.49), остави `raw_qty = 2`, `pieces_per_pack = 1`, `unit_price_no_vat = 1.247`.
   - Само ако на фактурата е фактуриран 1 КАШОН/СТЕК и цената е за целия кашон (напр. Кока-Кола: К-во = 1, Ед. цена = 11.50 за стек от 12 бр., Сума = 11.50), задай `pieces_per_pack = 12` и раздели цената на 12 (`unit_price_no_vat = 0.9583`).
4. ПОРЕДНОСТ И МАТЕМАТИКА: Четеш всеки ред от 1 до края без да сливаш еднакви артикули на различни редове (напр. платен ред 10 бр. и отделен бонус ред 2 бр. остават два отделни реда!)."""

    raw_json, used_model = call_gemini_with_fallback(
        client,
        [types.Part.from_bytes(data=media_bytes, mime_type=mime_type), extract_prompt],
        ExtractedInvoice,
        temperature=0.0
    )
    extracted = ExtractedInvoice.model_validate_json(raw_json)

    # Избор на топ кандидати от номенклатурата за бързо и прецизно свързване
    doc_item_names = [r.raw_name for r in extracted.rows]
    candidates = get_top_candidates(doc_item_names, nom_df, top_k=90)
    catalog_lines = "\n".join([f"{art}: {name}" for art, name in candidates])

    items_for_match = "\n".join([
        f"Ред {r.row_no}: {clean_supplier_prefix(r.raw_name)} (оригинал: {r.raw_name})"
        for r in extracted.rows
    ])

    match_prompt = f"""Свържи всеки ред от фактурата с най-точния Арт № от списъка по-долу.
СПЕЦИАЛНИ ПРАВИЛА НА ПОТРЕБИТЕЛЯ (СПАЗВАЙ ГИ С ПРЕДИМСТВО):
{rules_text}

ДОПЪЛНИТЕЛНИ ПРАВИЛА ЗА СЪОТВЕТСТВИЕ:
- Използвай транслитерация кирилица/латиница (ХЕЛЛ = Хел, КСИКСО = Хихо, ЧИО = Чио, ЛЕЙС = Lay's, ЛОАКЕР = Лоакер, МИЗО = Мляко 50мл Арт № 4, БИАНЧИ 1КГ = Кафе Бианчи Арт № 1).
- Спазвай точните милилитри и грамажи (250мл != 500мл, 500мл != 700мл, 120гр != 250гр).
- НИКОГА не свързвай храни/напитки със списания, вестници или нехранителни стоки. Ако няма добро съвпадение, върни null.

СПИСЪК С АРТИКУЛИ ОТ НОМЕНКЛАТУРАТА (Арт №: Име):
{catalog_lines}

РЕДОВЕ ОТ ФАКТУРАТА:
{items_for_match}"""

    match_json, _ = call_gemini_with_fallback(
        client,
        [match_prompt],
        MatchedInvoice,
        temperature=0.0
    )
    matched = MatchedInvoice.model_validate_json(match_json)
    match_map = {m.row_no: m.art_no for m in matched.matches}
    nom_lookup = dict(zip(nom_df["art_no"], nom_df["name"]))

    final_rows = []
    for idx, r in enumerate(extracted.rows, start=1):
        # Гарантирана нулева цена при бонус или 100% отстъпка
        if r.is_bonus_or_100_discount or (r.line_total_no_vat == 0.0 and r.unit_price_no_vat == 0.0):
            qty = float(r.raw_qty) * max(1, int(r.pieces_per_pack))
            price_no_vat = 0.0
        else:
            pack = max(1, int(r.pieces_per_pack))
            qty = float(r.raw_qty) * pack
            price_no_vat = float(r.unit_price_no_vat)
            # Ако моделът е подал цена на кашон без да я раздели на pack, я делим
            if pack > 1 and r.line_total_no_vat > 0:
                expected_unit = r.line_total_no_vat / qty
                if abs(price_no_vat - expected_unit) > 0.02 and abs((price_no_vat / pack) - expected_unit) <= 0.02:
                    price_no_vat = round(price_no_vat / pack, 6)
            # Математическа самопроверка при pack == 1 и разминаване на количеството спрямо стойността
            if pack == 1 and r.line_total_no_vat > 0 and price_no_vat > 0:
                calc_total = round(qty * price_no_vat, 2)
                if abs(calc_total - round(r.line_total_no_vat, 2)) > 0.05:
                    inferred_qty = round(r.line_total_no_vat / price_no_vat)
                    if inferred_qty > 0 and abs(inferred_qty * price_no_vat - r.line_total_no_vat) <= 0.05:
                        qty = float(inferred_qty)

        art_no = match_map.get(r.row_no)
        if art_no is not None:
            art_no = str(art_no).strip()
            if art_no not in nom_lookup:
                art_no = None

        nom_name = nom_lookup.get(art_no, "") if art_no else ""
        art_no, nom_name, qty, price_no_vat = apply_special_pack_rules(
            r.raw_name, art_no, nom_name, qty, price_no_vat
        )
        if art_no and not nom_name:
            nom_name = nom_lookup.get(art_no, "")

        price_with_vat = round(price_no_vat * 1.20, 4) if price_no_vat > 0 else 0.0
        price_no_vat_clean = round(price_no_vat, 4) if price_no_vat > 0 else 0.0
        qty_clean = int(qty) if float(qty).is_integer() else round(qty, 3)

        final_rows.append({
            "№": idx,
            "Артикул": nom_name if nom_name else "",
            "Количество": qty_clean,
            "Доставна цена с ДДС": price_with_vat,
            "Доставна цена без ДДС": price_no_vat_clean,
            "Артикулен номер": art_no if art_no else "",
            "_Проверка (Фактура -> Номенклатура)": r.raw_name
        })

    return {
        "file_name": file_name,
        "invoice_number": extracted.invoice_number or re.sub(r"\.[^.]+$", "", file_name),
        "supplier_name": extracted.supplier_name,
        "supplier_eik": extracted.supplier_eik,
        "currency": extracted.currency or "BGN",
        "model": used_model,
        "df": pd.DataFrame(final_rows)
    }

# ---------------------------------------------------------
# 6. ПОМОЩНИ ФУНКЦИИ ЗА EXCEL И I-CASH
# ---------------------------------------------------------
def build_icash_excel(df: pd.DataFrame) -> bytes:
    export_df = pd.DataFrame({
        "Артикулен номер": df["Артикулен номер"],
        "Артикул": df["Артикул"],
        "Количество": df["Количество"],
        "Доставна цена без ДДС": df["Доставна цена без ДДС"],
        "Доставна цена с ДДС": df["Доставна цена с ДДС"],
        "Отстъпка %": 0,
        "ДДС %": 20,
        "Мярка": "бр.",
        "Партида": "",
        "Срок на годност": "",
        "Баркод": "",
        "Забележка": df["_Проверка (Фактура -> Номенклатура)"]
    })
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        export_df.to_excel(writer, index=False, sheet_name="Import")
    return buf.getvalue()

def match_partner_index(partners: list, supplier_name: str, supplier_eik: str) -> int:
    if not partners:
        return 0
    eik_clean = re.sub(r"\D", "", str(supplier_eik or ""))
    sup_clean = re.sub(r"[^a-zа-я0-9]+", " ", str(supplier_name or "").lower()).strip()

    if eik_clean and len(eik_clean) >= 9:
        for i, p in enumerate(partners):
            p_eik = re.sub(r"\D", "", str(p.get("bulstat") or p.get("eik") or p.get("vat_number") or ""))
            if eik_clean in p_eik or (p_eik and p_eik in eik_clean):
                return i

    if sup_clean:
        sup_tokens = {t for t in sup_clean.split() if len(t) >= 3 and t not in {"еоод", "оод", "еад", "ад", "ет"}}
        best_i, best_score = 0, 0
        for i, p in enumerate(partners):
            p_name = re.sub(r"[^a-zа-я0-9]+", " ", str(p.get("name", "")).lower())
            p_tokens = set(p_name.split())
            score = len(sup_tokens & p_tokens)
            if score > best_score:
                best_score = score
                best_i = i
        if best_score > 0:
            return best_i
    return 0

def send_single_doc_to_icash(client, doc: dict, partner_id: int) -> tuple[bool, str]:
    df = doc["df"]
    valid_rows = df[df["Артикулен номер"].astype(str).str.strip() != ""]
    if valid_rows.empty:
        return False, "Няма редове с попълнен Артикулен номер."

    items_payload = []
    for r in valid_rows.itertuples(index=False):
        items_payload.append({
            "article_id": str(r[5]).strip(),
            "quantity": float(r[2]),
            "price": float(r[4]),
            "name": str(r[1])
        })

    try:
        res = client.create_delivery_draft(
            partner_id=partner_id,
            invoice_number=str(doc["invoice_number"]),
            items=items_payload
        )
        return True, str(res)
    except Exception as e:
        return False, f"Грешка при запис в I-CASH: {e}"

# ---------------------------------------------------------
# 7. СТРАНИЧНО МЕНЮ (SIDEBAR)
# ---------------------------------------------------------
with st.sidebar:
    if GEMINI_API_KEY:
        st.success("Google Gemini API Key: Активен ✅")
    else:
        st.error("Липсва GEMINI_API_KEY в Secrets!")

    st.subheader("1. Номенклатура")
    uploaded_nom = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    nom_df = load_nomenclature_df(uploaded_nom)
    if not nom_df.empty:
        st.info(f"Използва се локален nomenklatura.xls ({len(nom_df)} артикула)")
    else:
        st.warning("Няма заредена номенклатура.")

    st.subheader("2. Специални правила (Памет)")
    edited_rules = st.text_area(
        "Правила за съответствия и изключения:",
        value=st.session_state["rules_text"],
        height=160
    )
    st.session_state["rules_text"] = edited_rules

    if st.button("Запази правилата завинаги", use_container_width=True):
        ok, msg = save_rules_to_github(edited_rules)
        if ok:
            st.success(msg)
        else:
            st.warning(msg)

    st.download_button(
        label="Изтегли обновения rules.txt",
        data=(edited_rules.strip() + "\n").encode("utf-8"),
        file_name="rules.txt",
        mime="text/plain",
        use_container_width=True
    )

    st.subheader("3. Връзка с I-CASH (Чернова)")
    icash_url = st.text_input("I-CASH API URL", value="https://v4.icash.bg/clientapi/v1")
    if st.button("Свържи се с I-CASH", use_container_width=True):
        if ICashClient is None:
            st.error("Липсва файл icash_api.py в хранилището.")
        elif not ICASH_API_KEY or not ICASH_SECRET_KEY:
            st.error("Липсват ICASH_API_KEY или ICASH_SECRET_KEY в Secrets.")
        else:
            try:
                client = ICashClient(
                    api_key=ICASH_API_KEY,
                    secret_key=ICASH_SECRET_KEY,
                    warehouse_id=int(ICASH_STOCK_ID),
                    user_id=int(ICASH_USER_ID),
                    base_url=icash_url
                )
                partners = client.get_partners()
                st.session_state["icash_client"] = client
                st.session_state["icash_partners"] = partners
                st.success(f"Успешна връзка с I-CASH! ({len(partners)} контрагента)")
            except Exception as e:
                st.error(f"Грешка при вход: {e}")

    if st.session_state["icash_client"] is not None:
        st.caption("Статус I-CASH: Свързан 🟢")

# ---------------------------------------------------------
# 8. ОСНОВЕН ЕКРАН: КАЧВАНЕ, ОБРАБОТКА И РЕДАКЦИЯ
# ---------------------------------------------------------
st.title("🧾 Автоматичен импорт на фактури към I-CASH")

uploaded_files = st.file_uploader(
    "Качете една или няколко фактури / стокови разписки (снимки или PDF)",
    type=["jpg", "jpeg", "png", "webp", "pdf"],
    accept_multiple_files=True
)

if uploaded_files and st.button("🚀 Генерирай файлове за импорт", type="primary"):
    if not GEMINI_API_KEY:
        st.error("Моля, добавете GEMINI_API_KEY в Secrets.")
    elif nom_df.empty:
        st.error("Моля, заредете номенклатура.")
    else:
        total_files = len(uploaded_files)
        progress_bar = st.progress(0, text=f"Паралелна обработка на {total_files} документа...")
        results_ordered = [None] * total_files
        errors = []

        max_workers = min(4, total_files)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_idx = {
                executor.submit(
                    process_single_document,
                    f.name,
                    f.getvalue(),
                    nom_df,
                    st.session_state["rules_text"]
                ): i
                for i, f in enumerate(uploaded_files)
            }
            completed = 0
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                fname = uploaded_files[idx].name
                try:
                    results_ordered[idx] = future.result()
                except Exception as e:
                    errors.append(f"Грешка при {fname}: {e}")
                completed += 1
                progress_bar.progress(
                    completed / total_files,
                    text=f"Обработени {completed} от {total_files} документа..."
                )

        progress_bar.empty()
        for err in errors:
            st.error(err)
        st.session_state["processed_docs"] = [r for r in results_ordered if r is not None]

# Показване на обработените документи
docs = st.session_state.get("processed_docs", [])
if docs:
    nom_options = [f"{r.art_no} | {r.name}" for r in nom_df.itertuples(index=False)]
    nom_map_by_code = {str(r.art_no): str(r.name) for r in nom_df.itertuples(index=False)}
    partners = st.session_state.get("icash_partners", [])
    partner_labels = [f"{p.get('name', '')} (ЕИК: {p.get('bulstat') or p.get('eik') or '-'})" for p in partners]
    selected_partner_ids = {}

    for d_idx, doc in enumerate(docs):
        st.markdown("---")
        st.subheader(f"Документ {d_idx + 1}/{len(docs)}: Фактура No {doc['invoice_number']} ({doc['file_name']})")
        st.caption(
            f"Валута: {doc['currency']} | Модел: {doc['model']} | "
            f"Разчетен доставчик: {doc['supplier_name']} | ЕИК: {doc['supplier_eik']}"
        )

        df_current = doc["df"]
        row_labels = [
            f"Ред {int(r['№'])}: {r['_Проверка (Фактура -> Номенклатура)']}"
            for _, r in df_current.iterrows()
        ]

        c1, c2, c3 = st.columns([2, 2, 1])
        with c1:
            sel_row_label = st.selectbox(
                "1. Избери ред от фактурата:",
                options=row_labels,
                key=f"sel_row_{d_idx}"
            )
        with c2:
            sel_nom_label = st.selectbox(
                "2. Търси по име или Арт №:",
                options=[""] + nom_options,
                index=0,
                placeholder="Choose an option",
                key=f"sel_nom_{d_idx}"
            )
        with c3:
            st.write("")
            st.write("")
            if st.button("Приложи и запомни", key=f"apply_rule_{d_idx}", use_container_width=True):
                if sel_row_label and sel_nom_label:
                    r_num = int(sel_row_label.split(":")[0].replace("Ред", "").strip())
                    chosen_code = sel_nom_label.split("|")[0].strip()
                    chosen_name = nom_map_by_code.get(chosen_code, "")
                    raw_invoice_text = df_current.loc[df_current["№"] == r_num, "_Проверка (Фактура -> Номенклатура)"].values[0]

                    df_current.loc[df_current["№"] == r_num, "Артикулен номер"] = chosen_code
                    df_current.loc[df_current["№"] == r_num, "Артикул"] = chosen_name
                    st.session_state["processed_docs"][d_idx]["df"] = df_current

                    new_rule = f"- '{raw_invoice_text}' влиза под Арт № {chosen_code} ({chosen_name})."
                    if new_rule not in st.session_state["rules_text"]:
                        st.session_state["rules_text"] = st.session_state["rules_text"].strip() + "\n" + new_rule
                        ok, msg = save_rules_to_github(st.session_state["rules_text"])
                        if ok:
                            st.success(f"Приложено и {msg}")
                        else:
                            st.warning(f"Приложено, но: {msg}")
                    st.rerun()

        table_height = (len(df_current) + 1) * 35 + 12
        edited_df = st.data_editor(
            df_current,
            hide_index=True,
            use_container_width=True,
            height=table_height,
            disabled=["№", "_Проверка (Фактура -> Номенклатура)"],
            key=f"editor_{d_idx}"
        )
        st.session_state["processed_docs"][d_idx]["df"] = edited_df

        col_dl, col_icash = st.columns([1, 2])
        with col_dl:
            excel_bytes = build_icash_excel(edited_df)
            st.download_button(
                label=f"Изтегли import_{doc['invoice_number']}.xlsx",
                data=excel_bytes,
                file_name=f"import_{doc['invoice_number']}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"dl_{d_idx}"
            )

        with col_icash:
            if st.session_state["icash_client"] is not None and partners:
                default_p_idx = match_partner_index(partners, doc["supplier_name"], doc["supplier_eik"])
                p_col1, p_col2 = st.columns([2, 1])
                with p_col1:
                    chosen_p_label = st.selectbox(
                        "Доставчик в I-CASH:",
                        options=partner_labels,
                        index=default_p_idx,
                        key=f"partner_{d_idx}"
                    )
                    p_idx = partner_labels.index(chosen_p_label)
                    selected_partner_ids[d_idx] = partners[p_idx]["id"]
                with p_col2:
                    st.write("")
                    st.write("")
                    if st.button("Запиши като ЧЕРНОВА", key=f"send_one_{d_idx}", use_container_width=True):
                        ok, msg = send_single_doc_to_icash(
                            st.session_state["icash_client"],
                            st.session_state["processed_docs"][d_idx],
                            selected_partner_ids[d_idx]
                        )
                        if ok:
                            st.success(f"Готово: {msg}")
                        else:
                            st.error(msg)

    if len(docs) >= 2 and st.session_state["icash_client"] is not None and partners:
        st.markdown("---")
        if st.button(
            f"📦 Запиши ВСИЧКИ {len(docs)} фактури като отделни ЧЕРНОВИ в I-CASH",
            type="primary",
            use_container_width=True
        ):
            for d_idx, doc in enumerate(st.session_state["processed_docs"]):
                pid = selected_partner_ids.get(d_idx, partners[0]["id"])
                ok, msg = send_single_doc_to_icash(st.session_state["icash_client"], doc, pid)
                if ok:
                    st.success(f"Фактура No {doc['invoice_number']}: {msg}")
                else:
                    st.error(f"Фактура No {doc['invoice_number']}: {msg}")
