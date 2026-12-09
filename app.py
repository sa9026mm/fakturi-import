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
    confidence: float = Field(default=0.0, description="Confidence from 0.0 to 1.0; use at least 0.85 only when product type, brand, size and flavor all match")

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

_PRODUCT_FAMILIES = [
    ("protein_bar", ("протеинов бар", "protein bar", "протеин бар")),
    ("flapjack", ("флап джак", "flap jack", "flapjack")),
    ("protein_chips", ("протеинов чипс", "protein chips")),
    ("chips", ("чипс", "chips")),
    ("instant_noodles", ("инстантни нудъл", "инстантни нудълс", "instant noodles", "спагети")),
    ("shake", ("протеинов шейк", "protein shake")),
    ("wafer", ("вафла", "вафли", "wafer")),
    ("beer", ("бира", "beer")),
    ("wine", ("вино", "wine")),
    ("vodka", ("водка", "vodka")),
]
_DISTINCTIVE_VARIANTS = (
    "дубай", "барбекю", "морска сол", "кетчуп", "гъби", "говеждо", "пилешко",
    "лешник", "прасков", "ягод", "вишн", "череш", "лимон", "портокал",
    "кокос", "ванил", "кафе", "сирене", "боровин", "ябълк",
)
_BRAND_ALIASES = {
    "fitspo": ("fitspo", "fit spo", "фитспо", "фит спо"),
    "milka": ("milka", "милка"),
    "oreo": ("oreo", "орео"),
    "loacker": ("loacker", "лоакер"),
    "lays": ("lays", "лейс", "lays's"),
    "ruffles": ("ruffles", "рафълс", "рафлес"),
    "big_lunch": ("big lunch", "биг ланч"),
    "prestige": ("prestige", "престиж"),
}

def _match_text_features(value):
    text = normalize_text(value)
    text = re.sub(r"\bпротеин\.бар\b", "протеин бар", text, flags=re.I)
    text = re.sub(r"\b(?:партида|парт|lot)\s*[:№#]?\s*[a-zа-я0-9/-]+", " ", text, flags=re.I)
    text = re.sub(r"\b(?:19|20)\d{2}[-./]\d{1,2}[-./]\d{1,2}\b", " ", text)
    text = re.sub(r"\bl\d{5,}\b", " ", text, flags=re.I)

    sizes = set()
    for amount, unit in re.findall(r"(?<!\d)(\d+(?:\.\d+)?)\s*(мл|ml|л|l|гр|г|g|кг|kg)\b", text, flags=re.I):
        value_num = float(amount)
        unit = unit.lower()
        if unit in {"л", "l"}:
            sizes.add(("volume_ml", round(value_num * 1000)))
        elif unit in {"мл", "ml"}:
            sizes.add(("volume_ml", round(value_num)))
        elif unit in {"кг", "kg"}:
            sizes.add(("weight_g", round(value_num * 1000)))
        else:
            sizes.add(("weight_g", round(value_num)))

    family = next((name for name, phrases in _PRODUCT_FAMILIES if any(p in text for p in phrases)), "")
    variants = {v for v in _DISTINCTIVE_VARIANTS if v in text}
    brands = {brand for brand, aliases in _BRAND_ALIASES.items() if any(alias in text for alias in aliases)}
    tokens = set(re.findall(r"[а-яa-z]+|\d+", text))
    tokens = {t for t in tokens if t not in {"гр", "г", "мл", "л", "бр", "брой", "x", "х"}}
    return {"text": text, "sizes": sizes, "family": family, "variants": variants, "brands": brands, "tokens": tokens}

def _compatible_product_features(query, candidate):
    if query["family"] and candidate["family"] and query["family"] != candidate["family"]:
        return False
    if query["brands"] and candidate["brands"] and query["brands"].isdisjoint(candidate["brands"]):
        return False
    if query["sizes"] and candidate["sizes"]:
        # A visible weight/volume is a product identity attribute, not a fuzzy hint.
        if query["sizes"].isdisjoint(candidate["sizes"]):
            return False
    if query["variants"] and candidate["variants"] and query["variants"].isdisjoint(candidate["variants"]):
        return False
    if "дубай" in query["variants"] and "дубай" not in candidate["variants"]:
        return False
    return True

def build_catalog_match_index(df_nomen):
    index = []
    by_token = {}
    for _, row in df_nomen.iterrows():
        name = str(row.get("Име на артикул", "")).strip()
        art = pd.to_numeric(row.get("Арт №"), errors="coerce")
        if not name or pd.isna(art):
            continue
        item = {"art_no": int(art), "name": name, "features": _match_text_features(name)}
        item_idx = len(index)
        index.append(item)
        for token in item["features"]["tokens"]:
            by_token.setdefault(token, set()).add(item_idx)
    return {"items": index, "by_token": by_token}

def find_catalog_candidates(doc_name, catalog_index, limit=8):
    query = _match_text_features(doc_name)
    candidates = []
    possible_indices = set()
    for token in query["tokens"]:
        possible_indices.update(catalog_index["by_token"].get(token, set()))
    for item_idx in possible_indices:
        item = catalog_index["items"][item_idx]
        candidate = item["features"]
        if not _compatible_product_features(query, candidate):
            continue
        if not query["tokens"] or not candidate["tokens"]:
            continue
        overlap = len(query["tokens"] & candidate["tokens"]) / max(1, len(query["tokens"] | candidate["tokens"]))
        sequence = SequenceMatcher(None, query["text"], candidate["text"]).ratio()
        score = 0.55 * sequence + 0.45 * overlap
        if score >= 0.18:
            candidates.append({"art_no": item["art_no"], "name": item["name"], "score": round(score, 4)})
    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates[:limit]

def apply_unit_conversion(doc_name, art_no, qty, price_no_vat, nomenclature_name=""):
    name_norm = normalize_text(doc_name)
    is_tea_pack = "чай" in name_norm
    if is_tea_pack and qty > 0:
        return round(qty * 25.0, 4), round(price_no_vat / 25.0, 4)

    is_bianchi_1kg = ("бианчи" in name_norm or "bianchi" in name_norm) and any(k in name_norm for k in ["1кг", "1kg", "1000г", "1000g"])
    if is_bianchi_1kg and qty > 0 and qty < 50:
        return round(qty * 140.0, 4), round(price_no_vat / 140.0, 4)

    is_milk_1l = ("мляко" in name_norm or "milk" in name_norm) and any(k in name_norm for k in ["1л", "1 л", "1.0л", "1000мл", "1000 мл"])
    if is_milk_1l and qty > 0 and qty < 15:
        return round(qty * 20.0, 4), round(price_no_vat / 20.0, 4)

    # Some nomenclature entries define a selling pack explicitly, e.g.
    # "Зайо Байо Лукс 45 гр / 20 бр. чувал". Convert a billed sack/pack
    # into individual pieces and its price into a per-piece price.
    nomenclature_text = str(nomenclature_name or "")
    pack_match = re.search(r"(\d+)\s*бр\.?", nomenclature_text, flags=re.IGNORECASE)
    pack_markers = ["чувал", "пакет", "опаков", "кутия", "стек"]
    nomenclature_norm = normalize_text(nomenclature_text)
    if pack_match and any(marker in nomenclature_norm for marker in pack_markers) and qty > 0:
        pack_size = int(pack_match.group(1))
        if pack_size > 1:
            return round(qty * pack_size, 4), round(price_no_vat / pack_size, 4)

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
        catalog_match_index = build_catalog_match_index(df_clean)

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
3) ROW ALIGNMENT & MATH CHECK: Read column headings first and match every value to its own horizontal row, including invoices photographed at an angle. Carefully distinguish base unit price, discount, final unit price, and line amount. Use unit_price_after_discount and line_total_after_discount for the final discounted figures exactly as printed. Sum the line totals after converting VAT basis as specified below and compare with invoice_net_total (tax base / total excluding VAT).
4) DISCOUNTS & 100% BONUS LINES:
   - If a line has 'Арт. отст %' = 100.00 or final 'Сума' = 0.000, or is immediately followed by a separate line '100% Търг. Отстъпка' with a negative amount canceling the item's value, set unit_price_after_discount = 0.0 and line_total_after_discount = 0.0, and DO NOT output the discount line as a separate product!
   - Use the printed final unit price after discount when present. Do not subtract a discount a second time.
5) PACKS / BOXES ('/X 6/', '/X 12/', '/X 24/'):
   - Set pieces_per_pack > 1 ONLY when the invoice bills by pack/box AND the printed unit price is for the ENTIRE pack/box (for example: '3' packs of 'ВОДКА ФЛИРТ 0.5л /X 6/' where 1 pack costs 19.48 and total is 58.44 -> raw quantity 3, pieces_per_pack 6, printed final unit price 19.48).
   - If the invoice already lists individual pieces, set pieces_per_pack = 1.
6) VAT HANDLING: Set prices_include_vat = true only when headings for the FINAL unit price and line amount explicitly say "с ДДС" / "вкл. ДДС"; otherwise false. Return the final discounted unit price and line amount exactly as printed (do not convert VAT in the model). invoice_net_total must be the tax base excluding VAT. The app will convert printed VAT-inclusive values to net exactly once. Use final-price columns, not base-price columns.
7) SUPPLIER: Always extract the SELLER/ISSUER company name and 9-digit EIK from the top header (NEVER the buyer 'СТЕО 17 ЕООД' or EIK '205840843')."""
                try:
                    response, used_model = generate_with_fallback(client, [content_item, prompt], InvoiceData)
                    data = response_to_dict(response)
                    rows_data = data.get('rows', [])
                    # Reconcile repeated-item rows against the invoice tax base. If
                    # removing one earlier duplicate (a common blank-price bonus row)
                    # makes the line totals match the printed tax base, force it free.
                    invoice_net_total = float(data.get('invoice_net_total', 0.0) or 0.0)
                    prices_include_vat = bool(data.get('prices_include_vat', False))
                    vat_divisor = 1.20 if prices_include_vat else 1.0
                    if invoice_net_total > 0 and len(rows_data) > 1:
                        row_amounts = []
                        row_keys = []
                        for row in rows_data:
                            qty_for_total = float(row.get('raw_qty', 1) or 0) * max(1, int(row.get('pieces_per_pack', 1) or 1))
                            unit_price = float(row.get('unit_price_after_discount', 0.0) or 0.0) / vat_divisor
                            printed_total = float(row.get('line_total_after_discount', 0.0) or 0.0) / vat_divisor
                            row_amounts.append(printed_total if printed_total > 0 else qty_for_total * unit_price)
                            row_keys.append(normalize_text(clean_invoice_item_name(row.get('doc_name', ''))))
                        current_sum = sum(row_amounts)
                        if current_sum > invoice_net_total + max(0.05, invoice_net_total * 0.005):
                            candidates = []
                            for row_idx, row_amount in enumerate(row_amounts):
                                if row_amount <= 0 or not row_keys[row_idx]:
                                    continue
                                if any(row_keys[other_idx] == row_keys[row_idx] for other_idx in range(row_idx + 1, len(row_keys))):
                                    remaining = current_sum - row_amount
                                    if abs(remaining - invoice_net_total) <= max(0.05, invoice_net_total * 0.005):
                                        candidates.append(row_idx)
                            if len(candidates) == 1:
                                bonus_idx = candidates[0]
                                rows_data[bonus_idx]['unit_price_after_discount'] = 0.0
                                rows_data[bonus_idx]['line_total_after_discount'] = 0.0
                        # A vision model may misread a blank bonus row by splitting
                        # the invoice total across two identical consecutive items.
                        # For a two-line invoice containing only the same item, test
                        # whether one row's implied paid price matches the sibling's
                        # extracted price. If exactly one row fits, keep that row paid.
                        if len(rows_data) == 2 and row_keys[0] and row_keys[0] == row_keys[1]:
                            quantities = [
                                float(row.get('raw_qty', 1) or 0) * max(1, int(row.get('pieces_per_pack', 1) or 1))
                                for row in rows_data
                            ]
                            prices = [float(row.get('unit_price_after_discount', 0.0) or 0.0) / vat_divisor for row in rows_data]
                            possible_paid_rows = []
                            for paid_idx in range(2):
                                sibling_idx = 1 - paid_idx
                                if quantities[paid_idx] <= 0 or prices[sibling_idx] <= 0:
                                    continue
                                implied_paid_price = invoice_net_total / quantities[paid_idx]
                                if abs(implied_paid_price - prices[sibling_idx]) <= max(0.01, prices[sibling_idx] * 0.015):
                                    possible_paid_rows.append((paid_idx, implied_paid_price))
                            if len(possible_paid_rows) == 1:
                                paid_idx, paid_price = possible_paid_rows[0]
                                bonus_idx = 1 - paid_idx
                                rows_data[bonus_idx]['unit_price_after_discount'] = 0.0
                                rows_data[bonus_idx]['line_total_after_discount'] = 0.0
                                rows_data[paid_idx]['unit_price_after_discount'] = paid_price * vat_divisor
                                rows_data[paid_idx]['line_total_after_discount'] = invoice_net_total * vat_divisor
                    unmatched_for_ai = []
                    resolved = {}
                    candidates_by_row = {}

                    for i, r in enumerate(rows_data):
                        art_no, info_str = check_rules_and_barcode(r.get('doc_name', ''), r.get('barcode', ''), df_clean, custom_rules)
                        if art_no is not None:
                            resolved[i] = (art_no, info_str)
                        else:
                            product_candidates = find_catalog_candidates(r.get('doc_name', ''), catalog_match_index)
                            if not product_candidates:
                                continue
                            exact_matches = [c for c in product_candidates if c["score"] >= 0.999]
                            if len(exact_matches) == 1:
                                exact = exact_matches[0]
                                resolved[i] = (float(exact["art_no"]), f"[Точно съвпадение] {exact['name']}")
                                continue
                            candidates_by_row[i] = product_candidates
                            unmatched_for_ai.append({
                                "row_index": i,
                                "invoice_name": str(r.get('doc_name', '')),
                                "candidates": [
                                    {"art_no": c["art_no"], "name": c["name"]}
                                    for c in product_candidates
                                ],
                            })

                    if unmatched_for_ai:
                        rules_hint = f"\nUser custom rules:\n{custom_rules}\n" if custom_rules.strip() else ""
                        match_prompt = f"""You match invoice product names to a store catalogue. For each invoice row, choose only one Art No from that row's supplied candidates.
Rules:
- Do not choose an item with a different product type, brand, weight/volume, or flavor.
- Similar brand names are not enough: a protein bar is not a flapjack; a 50 g item is not a 90 g item.
- If none of the candidates is the same product, return an empty chosen_art_no and confidence 0.
- Return confidence from 0 to 1; use 0.85 or higher only when type, brand, size and flavor agree.
{rules_hint}
Rows with their prefiltered compatible catalogue candidates (JSON):
{json.dumps(unmatched_for_ai, ensure_ascii=False)}"""
                        try:
                            m_resp, _ = generate_with_fallback(client, [match_prompt], CandidateMatchList)
                            m_data = response_to_dict(m_resp)
                            for m in m_data.get('matches', []):
                                try:
                                    r_idx = int(m.get('row_index'))
                                    art_f = float(str(m.get('chosen_art_no', '')).strip())
                                    confidence = float(m.get('confidence', 0) or 0)
                                except (TypeError, ValueError):
                                    continue
                                allowed = candidates_by_row.get(r_idx, [])
                                selected = next((c for c in allowed if int(c["art_no"]) == int(art_f)), None)
                                if selected is None or confidence < 0.85 or selected["score"] < 0.30:
                                    continue
                                source_features = _match_text_features(rows_data[r_idx].get('doc_name', ''))
                                selected_features = _match_text_features(selected["name"])
                                if not _compatible_product_features(source_features, selected_features):
                                    continue
                                resolved[r_idx] = (float(selected["art_no"]), f"[AI, потвърдено] {selected['name']}")
                        except Exception:
                            pass

                    import_rows = []
                    for i, r in enumerate(rows_data):
                        raw_q = float(r.get('raw_qty', 1))
                        ppp = max(1, int(r.get('pieces_per_pack', 1)))
                        qty = raw_q * ppp
                        price_no_vat = float(r.get('unit_price_after_discount', 0.0)) / vat_divisor
                        net_tot = float(r.get('line_total_after_discount', 0.0)) / vat_divisor

                        # The line amount is authoritative for free rows: never let
                        # an OCR-copied neighboring price make a zero-value row paid.
                        if net_tot <= 0:
                            price_no_vat = 0.0

                        if net_tot > 0 and price_no_vat > 0 and qty > 0:
                            calc_tot = qty * price_no_vat
                            if abs(calc_tot - net_tot) / net_tot > 0.15:
                                inferred_qty = round(net_tot / price_no_vat)
                                if inferred_qty >= 1 and abs(inferred_qty * price_no_vat - net_tot) / net_tot <= 0.05:
                                    qty = float(inferred_qty)

                        art_no, match_info = resolved.get(i, (None, "Не е намерен в номенклатурата"))
                        qty_before_conversion = qty
                        price_before_conversion = price_no_vat
                        nom_name = str(art_to_name.get(art_no, "")) if art_no is not None else ""
                        qty, price_no_vat = apply_unit_conversion(r.get('doc_name', ''), art_no, qty, price_no_vat, nom_name)
                        price_no_vat = round(price_no_vat, 4)
                        price_with_vat = round(price_no_vat * 1.20, 4)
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
                        cur_q = float(doc["df"].at[r_i, "_qty_before_conversion"])
                        cur_p = float(doc["df"].at[r_i, "_price_before_conversion"])
                        new_q, new_p = apply_unit_conversion(raw_doc, chosen_art, cur_q, cur_p)
                        doc["df"].at[r_i, "Артикулен номер"] = chosen_art
                        doc["df"].at[r_i, "Артикул"] = chosen_name
                        doc["df"].at[r_i, "Kоличество"] = new_q
                        doc["df"].at[r_i, "Доставна цена без ДДС"] = round(new_p, 4)
                        doc["df"].at[r_i, "Доставна цена с ДДС"] = round(new_p * 1.20, 4)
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
        disabled=["№"],
        height=table_height,
        key=f"ed_{idx}_{doc['file_name']}",
        use_container_width=True
    )
    edited_dfs_map[idx] = edited_df

    full_export_df = doc["df"].copy()
    for col in edited_df.columns:
        if col in full_export_df.columns and len(edited_df) == len(full_export_df):
            full_export_df[col] = edited_df[col].values
    export_df = full_export_df.drop(columns=["№", "_Проверка (Фактура -> Номенклатура)", "_raw_doc_name", "_qty_before_conversion", "_price_before_conversion"], errors="ignore")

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
