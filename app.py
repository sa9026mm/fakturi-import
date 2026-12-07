import streamlit as st
import pandas as pd
import io
import os
import re
import json
import time
import base64
import urllib.request
from typing import List, Optional
from pydantic import BaseModel, Field
from google import genai
from google.genai import types
from icash_api import ICashClient

st.set_page_config(page_title="Автоматичен импорт на фактури", page_icon="🧾", layout="wide")

# --- СХЕМА ЗА ИЗВЛИЧАНЕ ОТ ФАКТУРА ---
class InvoiceRow(BaseModel):
    invoice_row_no: int = Field(description="Пореден номер на реда от колона N/No на фактурата (1, 2, 3...)")
    doc_item_name: str = Field(description="Точното наименование на артикула от фактурата")
    raw_qty: float = Field(description="Фактурираното количество от колона Количество")
    pieces_per_pack: float = Field(default=1.0, description="Брой единични бройки в стек/кашон/кутия, само ако цената е за целия стек/кутия (напр. 6, 12, 24, 30, 100)")
    unit_price_no_vat: float = Field(description="Единична цена БЕЗ ДДС за 1 единична бройка (ако цената на фактурата е за стек/кутия, раздели на бройките в стека; ако има 100% отстъпка или сумата е 0, сложи 0.0)")
    net_line_total: float = Field(default=0.0, description="Обща нетна стойност/сума на реда БЕЗ ДДС от последната колона Стойност/Сума")
    ean: Optional[str] = Field(default="", description="Баркод / EAN ако е изписан")

class InvoiceData(BaseModel):
    supplier_name: str = Field(default="", description="Име на фирмата ДОСТАВЧИК (издател на фактурата, НИКОГА купувача СТЕО 17)")
    supplier_eik: str = Field(default="", description="ЕИК / БУЛСТАТ на ДОСТАВЧИКА (никога 205840843)")
    doc_number: str = Field(default="", description="Номер на фактурата / документа")
    currency: str = Field(default="EUR", description="Валута на документа: EUR или BGN")
    rows: List[InvoiceRow]

class MatchedItem(BaseModel):
    row_index: int
    matched_code: Optional[str] = Field(default=None, description="Точният Артикулен номер от номенклатурата или None ако няма подходящ")

class MatchResult(BaseModel):
    matches: List[MatchedItem]


# --- ПОМОЩНИ ФУНКЦИИ ---
def get_api_key() -> str:
    try:
        if "GEMINI_API_KEY" in st.secrets:
            return str(st.secrets["GEMINI_API_KEY"]).strip()
    except Exception:
        pass
    return os.environ.get("GEMINI_API_KEY", "").strip()


def save_rules_to_github(new_rules_text: str) -> tuple[bool, str]:
    try:
        token = ""
        try:
            if "GITHUB_TOKEN" in st.secrets:
                token = str(st.secrets["GITHUB_TOKEN"]).strip()
        except Exception:
            pass
        if not token:
            token = os.environ.get("GITHUB_TOKEN", "").strip()
        if not token:
            return False, "Липсва GITHUB_TOKEN в Secrets."

        repo = "sa9026mm/fakturi-import"
        path = "rules.txt"
        api_url = f"https://api.github.com/repos/{repo}/contents/{path}"
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "Streamlit-Fakturi-App"
        }

        sha = None
        try:
            req = urllib.request.Request(api_url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                sha = data.get("sha")
        except Exception:
            sha = None

        payload = {
            "message": "Update rules.txt from Streamlit app",
            "content": base64.b64encode(new_rules_text.encode("utf-8")).decode("utf-8")
        }
        if sha:
            payload["sha"] = sha

        req_put = urllib.request.Request(
            api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json"},
            method="PUT"
        )
        with urllib.request.urlopen(req_put, timeout=15) as resp:
            if resp.status in (200, 201):
                return True, "Запазено завинаги в GitHub!"
            return False, f"HTTP статус: {resp.status}"
    except Exception as e:
        return False, f"Грешка при запис в GitHub: {e}"


def load_rules() -> str:
    if os.path.exists("rules.txt"):
        try:
            with open("rules.txt", "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            pass
    return ""


def load_nomenclature(uploaded_file) -> pd.DataFrame:
    df = None
    if uploaded_file is not None:
        name = uploaded_file.name.lower()
        if name.endswith(".csv"):
            df = pd.read_csv(uploaded_file, dtype=str)
        else:
            df = pd.read_excel(uploaded_file, dtype=str)
    else:
        for fname in ["nomenklatura.xlsx", "nomenklatura.xls", "nomenklatura.csv"]:
            if os.path.exists(fname):
                if fname.endswith(".csv"):
                    df = pd.read_csv(fname, dtype=str)
                else:
                    df = pd.read_excel(fname, dtype=str)
                break

    if df is None or df.empty:
        return pd.DataFrame(columns=["code", "name", "barcode"])

    cols_lower = {str(c).strip().lower(): c for c in df.columns}
    code_col = next((cols_lower[k] for k in cols_lower if any(x in k for x in ["артикулен", "код", "code", "арт"])), df.columns[0])
    name_col = next((cols_lower[k] for k in cols_lower if any(x in k for x in ["артикул", "име", "наименование", "name"]) and cols_lower[k] != code_col), df.columns[1] if len(df.columns) > 1 else df.columns[0])
    bar_col = next((cols_lower[k] for k in cols_lower if any(x in k for x in ["баркод", "barcode", "ean"])), None)

    out = pd.DataFrame()
    out["code"] = df[code_col].fillna("").astype(str).str.strip()
    out["name"] = df[name_col].fillna("").astype(str).str.strip()
    out["barcode"] = df[bar_col].fillna("").astype(str).str.strip() if bar_col else ""
    out = out[(out["code"] != "") & (out["code"].str.lower() != "nan") & (out["name"] != "")].drop_duplicates(subset=["code"]).reset_index(drop=True)
    return out


def clean_supplier_prefix(text: str) -> str:
    t = str(text or "").strip()
    t = re.sub(r"^\d{5,7}\s+", "", t)
    t = re.sub(r"/\s*\d{1,3}\s*(?:бр\.?|бф|вп\s*пщ|мо/мв)?\s*$", "", t, flags=re.IGNORECASE)
    repl = [
        (r"\bВА\s+Б\.ЕМИ\b", "Еми"),
        (r"\bВА\s+Б\.ЛОКУМКИ\b", "Локумки"),
        (r"\bВ-ЛА\b", "Вафла"),
        (r"\bВ\.НАЯ\b", "Вафла Ная"),
        (r"\bПР\s+", "Престиж "),
        (r"\bБ-С\b", "Бисквити"),
        (r"\bТЕЧ\.ШОКОЛАД\b", "Течен шоколад"),
    ]
    for pat, rep in repl:
        t = re.sub(pat, rep, t, flags=re.IGNORECASE)
    return t.strip()


def normalize_text(text: str) -> str:
    t = clean_supplier_prefix(text).lower()
    translit = {
        "хейнекен": "heineken", "хайнекен": "heineken",
        "старопрамен": "staropramen", "пиринско": "pirinsko",
        "загорка": "zagorka", "каменица": "kamenitza",
        "ариана": "ariana", "шуменско": "shumensko",
        "кока кола": "coca cola", "кока-кола": "coca cola",
        "фанта": "fanta", "спрайт": "sprite", "швепс": "schweppes",
        "монстър": "monster", "фюзтий": "fuzetea",
        "хелл": "hell", "хел": "hell", "ксиксо": "xixo хихо",
        "милка": "milka", "орео": "oreo", "тук": "tuc",
        "барни": "barni", "бейк ролс": "bake rolls",
        "севън дейс": "7 days", "лото": "lotto",
        "чизи": "chizi cheezy", "юлкер": "ulker",
        "лаваца": "lavazza", "бианчи": "bianchi",
        "мизо": "mizo", "айриш": "irish",
        "лейс": "lays", "чио": "chio",
        "девин": "devin", "банкя": "bankya", "горна баня": "gorna banya",
        "велинград": "velingrad", "пирин": "pirin"
    }
    for k, v in translit.items():
        t = t.replace(k, v)
    t = re.sub(r"(\d+)[.,]5\s*л\b", r"\g<1>500мл", t)
    t = re.sub(r"\b0[.,]5\s*л\b", "500мл", t)
    t = re.sub(r"\b0[.,]33\s*л\b", "330мл", t)
    t = re.sub(r"\b0[.,]25\s*л\b", "250мл", t)
    t = re.sub(r"\b0[.,]75\s*л\b", "750мл", t)
    t = re.sub(r"\b0[.,]7\s*л\b", "700мл", t)
    t = re.sub(r"\b1[.,]0\s*л\b", "1л", t)
    return t


def check_rules_and_barcode(row: InvoiceRow, nomen_df: pd.DataFrame, rules_text: str) -> Optional[str]:
    if row.ean and len(str(row.ean).strip()) >= 8:
        ean_clean = str(row.ean).strip()
        m_bar = nomen_df[nomen_df["barcode"] == ean_clean]
        if not m_bar.empty:
            return str(m_bar.iloc[0]["code"])

    doc_low = row.doc_item_name.lower()
    if "mizo" in doc_low or "мизо" in doc_low:
        if not nomen_df[nomen_df["code"] == "4"].empty:
            return "4"
    if ("бианчи" in doc_low or "bianchi" in doc_low) and ("1кг" in doc_low or "1 кг" in doc_low or "1000" in doc_low):
        if not nomen_df[nomen_df["code"] == "1"].empty:
            return "1"

    if rules_text:
        norm_doc = normalize_text(row.doc_item_name)
        for line in rules_text.splitlines():
            line_s = line.strip()
            if not line_s:
                continue
            m_code = re.search(r"(?:арт\.?\s*№?|код)\s*[:\-]?\s*(\d+)", line_s, flags=re.IGNORECASE)
            if not m_code:
                m_code = re.search(r"->\s*(\d+)\s*$", line_s)
            if m_code:
                code_val = m_code.group(1).strip()
                left_part = line_s[:m_code.start()].lstrip("-•* ").strip()
                left_part = re.sub(r"(?:влизат\s+под|остави|запиши\s+като|се\s+води).*$", "", left_part, flags=re.IGNORECASE).strip()
                tokens = [w for w in re.findall(r"[a-zа-я0-9]+", normalize_text(left_part)) if len(w) >= 3]
                if tokens and all(tok in norm_doc for tok in tokens[:3]):
                    if not nomen_df[nomen_df["code"] == code_val].empty:
                        return code_val
    return None


def apply_unit_conversion_rules(doc_name: str, code: str, qty: float, price_no_vat: float) -> tuple[float, float]:
    """Прилага автоматичните правила за разфасовки на Бианчи, Мляко, Лаваца дози, Мед и Сметана Айриш."""
    name_low = str(doc_name or "").lower()
    code_str = str(code or "").strip()

    # 1. Кафе Бианчи 1кг -> 140 бр. под код 1
    if code_str == "1" or (("бианчи" in name_low or "bianchi" in name_low) and ("1кг" in name_low or "1 кг" in name_low or "1000" in name_low)):
        if qty < 50:
            return round(qty * 140.0, 3), round(price_no_vat / 140.0, 4)

    # 2. Mizo barista / Мляко 1л -> 20 бр. х 50мл под код 4
    if code_str == "4" or ("mizo" in name_low or "мизо" in name_low or ("мляко" in name_low and ("1л" in name_low or "1 л" in name_low or "1.0" in name_low))):
        if qty < 15:
            return round(qty * 20.0, 3), round(price_no_vat / 20.0, 4)

    # 3. Кафе Лаваца дози 100 бр. в кутия -> умножава по 100 и дели цената на 100
    if ("лаваца" in name_low or "lavazza" in name_low) and ("100" in name_low or "дози" in name_low or "dose" in name_low):
        if qty < 30 and price_no_vat > 5.0:
            return round(qty * 100.0, 3), round(price_no_vat / 100.0, 4)

    # 4. Мед 30 бр. в кутия -> умножава по 30 и дели цената на 30
    if ("мед" in name_low or "honey" in name_low) and ("30" in name_low):
        if qty < 25 and price_no_vat > 0.5:
            return round(qty * 30.0, 3), round(price_no_vat / 30.0, 4)

    # 5. Сметана Айриш / Митрам 10 бр. в опаковка -> умножава по 10 и дели цената на 10
    if ("сметана" in name_low and ("айриш" in name_low or "irish" in name_low or "митрам" in name_low)) and ("10" in name_low):
        if qty <= 50 and price_no_vat > 0.3:
            return round(qty * 10.0, 3), round(price_no_vat / 10.0, 4)

    return qty, price_no_vat


def generate_with_fallback(client: genai.Client, contents, schema_cls, models_order: List[str]):
    last_err = None
    for model_name in models_order:
        for attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema_cls,
                        temperature=0.05,
                    )
                )
                return resp.parsed, model_name
            except Exception as e:
                last_err = e
                err_str = str(e).lower()
                if "429" in err_str or "quota" in err_str or "503" in err_str or "504" in err_str:
                    time.sleep(2.5)
                    continue
                break
    raise RuntimeError(f"Грешка от Gemini API: {last_err}")


def process_single_invoice(client: genai.Client, file_bytes: bytes, mime_type: str, nomen_df: pd.DataFrame, rules_text: str):
    if mime_type.startswith("image/"):
        from PIL import Image
        img = Image.open(io.BytesIO(file_bytes))
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        max_dim = 1450
        if max(img.size) > max_dim:
            img.thumbnail((max_dim, max_dim))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        file_bytes = buf.getvalue()
        mime_type = "image/jpeg"

    extract_prompt = """
Извлечи ВСИЧКИ редове със стоки от прикачената фактура / стокова разписка.
ПРАВИЛА:
1. ДОСТАВЧИК: Извлечи името и ЕИК на ДОСТАВЧИКА (издателя на документа). НИКОГА не взимай купувача 'СТЕО 17 ЕООД' или ЕИК '205840843'.
2. ПЪЛНОТА И ПОРЕДНОСТ: Прочети ВСЕКИ номериран ред от първия (1) до последния преди общата сума. Никога не сливай и не пропускай редове със сходни имена или еднаква цена (напр. различни вкусове Лоакер, Чио Чипс, Хел, БББ, или подаръчни редове с #ПОД.).
3. КОЛИЧЕСТВА, СТЕКОВЕ И ОТСТЪПКИ:
   - Провери математически всеки ред: raw_qty * pieces_per_pack * unit_price_no_vat трябва да е равно на нетната Стойност (net_line_total) на реда!
   - Ако фактурата е издадена на кашони/стекове (напр. 1 кашон с /X 12/ или /X 6/ и цената в колоната е за ЦЕЛИЯ стек), задай pieces_per_pack = 12 (или 6) и раздели единичната цена на pieces_per_pack, за да получиш цената за 1 бройка.
   - Ако в името пише /X 24/ или (100 бр. / 30 бр. / 10 бр.), но цената в колоната вече е за 1 бройка (проверено чрез raw_qty * Ед.цена = Стойност), остави pieces_per_pack = 1!
   - Ако под артикул има ред '100% Търг. Отстъпка' (или колона Арт. отст % = 100.00 / Сума = 0.000), задай unit_price_no_vat = 0.0 за артикула и НЕ създавай отделен ред за отстъпката.
4. ВАЛУТА: Определи дали валутата на документа е BGN (лв.) или EUR (€).
"""
    part = types.Part.from_bytes(data=file_bytes, mime_type=mime_type)
    extracted, used_model = generate_with_fallback(
        client,
        [part, extract_prompt],
        InvoiceData,
        ["gemini-3.1-flash-lite", "gemini-3-flash-preview"]
    )

    # Математическа самопроверка на редовете
    for r in extracted.rows:
        if r.net_line_total > 0 and r.unit_price_no_vat > 0:
            calc_total = r.raw_qty * r.pieces_per_pack * r.unit_price_no_vat
            if abs(calc_total - r.net_line_total) > 0.15:
                inferred_qty = round(r.net_line_total / r.unit_price_no_vat)
                if inferred_qty >= 1 and abs(inferred_qty * r.unit_price_no_vat - r.net_line_total) <= 0.10:
                    r.raw_qty = float(inferred_qty)
                    r.pieces_per_pack = 1.0

    # Първо проверяваме правилата и баркода
    pre_matched = {}
    unmatched_indices = []
    for idx, r in enumerate(extracted.rows):
        found_code = check_rules_and_barcode(r, nomen_df, rules_text)
        if found_code:
            pre_matched[idx] = found_code
        else:
            unmatched_indices.append(idx)

    # Изпращаме останалите към Gemini с пълната номенклатура
    if unmatched_indices and not nomen_df.empty:
        catalog_lines = [f"{row.code}: {row.name}" for row in nomen_df.itertuples()]
        catalog_str = "\n".join(catalog_lines)
        items_to_match = [
            f"row_index={idx} | фактура='{extracted.rows[idx].doc_item_name}' | изчистено='{normalize_text(extracted.rows[idx].doc_item_name)}'"
            for idx in unmatched_indices
        ]
        match_prompt = f"""
Свържи всеки артикул от фактурата с най-точния Артикулен номер от НОМЕНКЛАТУРАТА по-долу.
ПРАВИЛА ЗА СВЪРЗВАНЕ:
1. ТРАНСЛИТЕРАЦИЯ И БРАНДОВЕ:
   - ХЕЛЛ / ХЕЛ = Hell (250мл = Арт № 388, НЕ 500мл!)
   - КСИКСО = Хихо (250мл = Арт № 2346)
   - АЙС КОФИ ХЕЛ = Хел Кафе 250мл (Арт № 1526)
   - ЧИЗИ / ЮЛКЕР = Бисквити Чизи / Ulker (НИКОГА шоколад!)
   - ВОДКА ФЛИРТ 0.5л = чиста Водка Флирт 500мл (НИКОГА овкусена 200мл!)
   - РАКИЯ БУРГАС 63 0.5л = Ракия Бургас 63 500мл (НЕ Перлова, освен ако не пише Перлова!)
   - ЛОТО = Lotto; МОНСТЪР = Monster; ФЮЗТИЙ = Fuzetea; МИЛКА = Milka; ТУК = TUC; БАРНИ = Barni; БЕЙК РОЛС = Bake Rolls; СЕВЪН ДЕЙС = 7 Days.
2. ТОЧЕН ГРАМАЖ И ОБЕМ: Спазвай стриктно грамажа и обема (120гр != 250гр, 250мл != 500мл, 500мл != 700мл).
3. КАТЕГОРИИ: Никога не свързвай храни/напитки/бисквити с вестници, списания, цигари или нехранителни стоки. Ако няма съвпадение, върни null.

СПЕЦИАЛНИ ПРАВИЛА ОТ ПОТРЕБИТЕЛЯ:
{rules_text}

АРТИКУЛИ ЗА СВЪРЗВАНЕ:
{chr(10).join(items_to_match)}

ПЪЛНА НОМЕНКЛАТУРА (Код: Име):
{catalog_str}
"""
        matched_res, _ = generate_with_fallback(
            client,
            [match_prompt],
            MatchResult,
            ["gemini-3.1-flash-lite", "gemini-3-flash-preview"]
        )
        valid_codes = set(nomen_df["code"].tolist())
        for m in matched_res.matches:
            if m.matched_code and str(m.matched_code).strip() in valid_codes:
                pre_matched[m.row_index] = str(m.matched_code).strip()

    code_to_name = dict(zip(nomen_df["code"], nomen_df["name"]))
    rows_out = []
    for idx, r in enumerate(extracted.rows):
        m_code = pre_matched.get(idx, "")
        m_name = code_to_name.get(m_code, "")
        qty = round(r.raw_qty * r.pieces_per_pack, 3)
        price_no_vat = round(r.unit_price_no_vat, 4)

        # Прилагане на правилата за разфасовки (Бианчи, Mizo/Мляко, Лаваца дози, Мед, Сметана Айриш)
        qty, price_no_vat = apply_unit_conversion_rules(r.doc_item_name, m_code, qty, price_no_vat)

        # Превалутиране от BGN в EUR ако документът е в лева
        if str(extracted.currency).upper() == "BGN":
            price_no_vat = round(price_no_vat / 1.95583, 4)

        price_with_vat = round(price_no_vat * 1.20, 4)
        rows_out.append({
            "№": idx + 1,
            "Артикул": m_name if m_name else r.doc_item_name,
            "Kоличество": qty,
            "Доставна цена с ДДС": price_with_vat,
            "Доставна цена без ДДС": price_no_vat,
            "Артикулен номер": m_code,
            "_Проверка (Фактура -> Номенклатура)": r.doc_item_name,
            "_raw_doc_name": r.doc_item_name,
            "_nomen_name": m_name
        })

    return {
        "supplier_name": extracted.supplier_name,
        "supplier_eik": extracted.supplier_eik,
        "doc_number": extracted.doc_number,
        "currency": extracted.currency,
        "used_model": used_model,
        "df": pd.DataFrame(rows_out)
    }


def build_icash_excel(df: pd.DataFrame) -> bytes:
    export_df = pd.DataFrame({
        "Артикул": df["Артикул"],
        "Kоличество": df["Kоличество"],
        "Доставна цена с ДДС": df["Доставна цена с ДДС"],
        "Доставна цена без ДДС": df["Доставна цена без ДДС"],
        "Артикулен номер": df["Артикулен номер"],
        "Баркод": "",
        "Мярка": "бр.",
        "ДДС група": "Б",
        "Отстъпка %": 0,
        "Партида": "",
        "Срок на годност": "",
        "Забележка": df["_Проверка (Фактура -> Номенклатура)"]
    })
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        export_df.to_excel(writer, index=False, sheet_name="Import")
    return buf.getvalue()


# --- СТРАНИЧЕН ПАНЕЛ (НАСТРОЙКИ) ---
with st.sidebar:
    st.header("Настройки")
    api_key = get_api_key()
    if api_key:
        st.caption("Google Gemini API Key: Активен ✅")
    else:
        api_key = st.text_input("Google Gemini API Key", type="password")

    st.subheader("1. Номенклатура")
    uploaded_nomen = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    nomen_df = load_nomenclature(uploaded_nomen)
    if not nomen_df.empty:
        st.info(f"Използва се локален nomenklatura.xls ({len(nomen_df)} артикула)")
    else:
        st.warning("Няма заредена номенклатура!")

    st.subheader("2. Специални правила (Памет)")
    if "rules_text" not in st.session_state:
        st.session_state["rules_text"] = load_rules()

    rules_input = st.text_area(
        "Правила за съответствия и изключения:",
        value=st.session_state["rules_text"],
        height=150,
        key="rules_editor"
    )
    if st.button("Запази правилата завинаги"):
        st.session_state["rules_text"] = rules_input
        with open("rules.txt", "w", encoding="utf-8") as f:
            f.write(rules_input)
        ok, msg = save_rules_to_github(rules_input)
        if ok:
            st.success(msg)
        else:
            st.warning(msg)

    st.download_button(
        "Изтегли обновения rules.txt",
        data=st.session_state["rules_text"].encode("utf-8"),
        file_name="rules.txt",
        mime="text/plain"
    )

    st.subheader("3. Връзка с I-CASH (Чернова)")
    icash_url = st.text_input("I-CASH API URL", value="https://v4.icash.bg/clientapi/v1")
    if st.button("Свържи се с I-CASH"):
        try:
            ic_key = st.secrets.get("ICASH_API_KEY", "")
            ic_sec = st.secrets.get("ICASH_SECRET_KEY", "")
            client_ic = ICashClient(icash_url, ic_key, ic_sec)
            client_ic.login()
            st.session_state["icash_client"] = client_ic
            st.session_state["icash_stores"] = client_ic.get_stores()
            st.session_state["icash_cashes"] = client_ic.get_cashes()
            st.session_state["icash_partners"] = client_ic.get_partners()
            st.success("Успешна връзка с I-CASH!")
        except Exception as e:
            st.error(f"Грешка при вход: {e}")


# --- ОСНОВЕН ЕКРАН ---
st.title("Автоматичен импорт на фактури")
uploaded_docs = st.file_uploader(
    "Качете снимки или PDF на фактури (може и няколко наведнъж)",
    type=["jpg", "jpeg", "png", "pdf"],
    accept_multiple_files=True
)

if st.button("Генерирай файлове за импорт", type="primary"):
    if not api_key:
        st.error("Моля, въведете валиден GEMINI_API_KEY.")
    elif nomen_df.empty:
        st.error("Моля, заредете файл с номенклатура.")
    elif not uploaded_docs:
        st.warning("Моля, качете поне една фактура.")
    else:
        g_client = genai.Client(api_key=api_key, http_options=types.HttpOptions(api_version="v1alpha"))
        results_list = []
        progress_bar = st.progress(0)
        status_txt = st.empty()
        total_files = len(uploaded_docs)
        for i, up_file in enumerate(uploaded_docs):
            status_txt.info(f"Обработка на документ {i+1} от {total_files}: {up_file.name}...")
            try:
                res = process_single_invoice(
                    g_client,
                    up_file.getvalue(),
                    up_file.type or "image/jpeg",
                    nomen_df,
                    st.session_state.get("rules_text", "")
                )
                res["filename"] = up_file.name
                results_list.append(res)
            except Exception as e:
                st.error(f"Грешка при {up_file.name}: {e}")
            progress_bar.progress((i + 1) / total_files)
        status_txt.empty()
        progress_bar.empty()
        st.session_state["processed_docs"] = results_list

# --- ВИЗУАЛИЗАЦИЯ НА РЕЗУЛТАТИТЕ ---
if "processed_docs" in st.session_state and st.session_state["processed_docs"]:
    nomen_options = [f"{r.code} - {r.name}" for r in nomen_df.itertuples()]
    code_to_name = dict(zip(nomen_df["code"], nomen_df["name"]))

    for doc_idx, doc in enumerate(st.session_state["processed_docs"]):
        st.markdown("---")
        doc_no_label = doc.get("doc_number") or doc.get("filename")
        st.subheader(f"Документ {doc_idx+1}/{len(st.session_state['processed_docs'])}: Фактура No {doc_no_label} ({doc.get('filename')})")
        st.caption(f"Валута: {doc.get('currency')} | Модел: {doc.get('used_model')} | Разчетен доставчик: {doc.get('supplier_name')} | ЕИК: {doc.get('supplier_eik')}")

        df_cur = doc["df"]
        if df_cur.empty:
            st.warning("Няма разчетени редове за този документ.")
            continue

        # Панел за бързо обучение и поправка
        with st.expander("Бързо търсене в номенклатурата и запомняне занапред:", expanded=True):
            c1, c2, c3 = st.columns([2, 3, 1])
            row_labels = [f"Ред {int(r['№'])}: {r['_Проверка (Фактура -> Номенклатура)']}" for _, r in df_cur.iterrows()]
            sel_row_label = c1.selectbox("1. Избери ред от фактурата:", row_labels, key=f"sel_row_{doc_idx}")
            sel_row_pos = row_labels.index(sel_row_label)

            sel_nomen_opt = c2.selectbox(
                "2. Търси по име или Арт No:",
                [""] + nomen_options,
                key=f"sel_nom_{doc_idx}"
            )
            if c3.button("Приложи и запомни", key=f"btn_learn_{doc_idx}"):
                if sel_nomen_opt:
                    chosen_code = sel_nomen_opt.split(" - ", 1)[0].strip()
                    chosen_name = code_to_name.get(chosen_code, "")
                    raw_doc_str = df_cur.at[sel_row_pos, "_Проверка (Фактура -> Номенклатура)"]

                    # Обновяване на реда + проверка за разфасовки
                    cur_qty = float(df_cur.at[sel_row_pos, "Kоличество"])
                    cur_price = float(df_cur.at[sel_row_pos, "Доставна цена без ДДС"])
                    new_qty, new_price = apply_unit_conversion_rules(raw_doc_str, chosen_code, cur_qty, cur_price)

                    df_cur.at[sel_row_pos, "Артикулен номер"] = chosen_code
                    df_cur.at[sel_row_pos, "Артикул"] = chosen_name
                    df_cur.at[sel_row_pos, "Kоличество"] = new_qty
                    df_cur.at[sel_row_pos, "Доставна цена без ДДС"] = new_price
                    df_cur.at[sel_row_pos, "Доставна цена с ДДС"] = round(new_price * 1.20, 4)
                    st.session_state["processed_docs"][doc_idx]["df"] = df_cur

                    # Записване на правилото в GitHub
                    clean_rule_key = clean_supplier_prefix(raw_doc_str)
                    new_rule_line = f"- {clean_rule_key} -> Арт № {chosen_code}"
                    cur_rules = st.session_state.get("rules_text", "")
                    if new_rule_line not in cur_rules:
                        updated_rules = (cur_rules + "\n" + new_rule_line).strip()
                        st.session_state["rules_text"] = updated_rules
                        with open("rules.txt", "w", encoding="utf-8") as f:
                            f.write(updated_rules)
                        ok, msg = save_rules_to_github(updated_rules)
                        if ok:
                            st.success(f"Приложено и запазено завинаги в GitHub: {new_rule_line}")
                        else:
                            st.warning(f"Приложено, но: {msg}")
                    st.rerun()

        display_cols = ["№", "Артикул", "Kоличество", "Доставна цена с ДДС", "Доставна цена без ДДС", "Артикулен номер", "_Проверка (Фактура -> Номенклатура)"]
        edited_df = st.data_editor(
            df_cur[display_cols],
            use_container_width=True,
            hide_index=True,
            height=(len(df_cur) + 1) * 36 + 12,
            disabled=["№", "_Проверка (Фактура -> Номенклатура)"],
            key=f"editor_{doc_idx}"
        )
        st.session_state["processed_docs"][doc_idx]["df"] = edited_df

        st.download_button(
            f"Изтегли import_{doc_no_label}.xlsx",
            data=build_icash_excel(edited_df),
            file_name=f"import_{doc_no_label}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dl_{doc_idx}"
        )

        # Изпращане на единичен документ към I-CASH
        if "icash_client" in st.session_state:
            with st.expander(f"Изпрати Фактура {doc_no_label} като ЧЕРНОВА в I-CASH", expanded=True):
                stores = st.session_state.get("icash_stores", [])
                cashes = st.session_state.get("icash_cashes", [])
                partners = st.session_state.get("icash_partners", [])

                sc1, sc2, sc3 = st.columns(3)
                store_opts = {f"{s.get('id')}-{s.get('name')}": s.get("id") for s in stores} or {"1-Обект 1": 1}
                cash_opts = {f"{c.get('id')}-{c.get('name')}": c.get("id") for c in cashes} or {"2-Каса 1": 2}
                partner_opts = {p.get("name", ""): p.get("id") for p in partners if p.get("name")}

                # Автоматичен избор на доставчик по ЕИК или име
                default_p_idx = 0
                p_names = list(partner_opts.keys())
                sup_eik = str(doc.get("supplier_eik") or "").strip()
                sup_name = str(doc.get("supplier_name") or "").lower().strip()
                for idx_p, p_obj in enumerate(partners):
                    if sup_eik and str(p_obj.get("bulstat", "")).strip() == sup_eik:
                        if p_obj.get("name") in p_names:
                            default_p_idx = p_names.index(p_obj.get("name"))
                            break
                    elif sup_name and sup_name[:8] in str(p_obj.get("name", "")).lower():
                        if p_obj.get("name") in p_names:
                            default_p_idx = p_names.index(p_obj.get("name"))
                            break

                sel_store = sc1.selectbox("Обект / Склад", list(store_opts.keys()), key=f"st_{doc_idx}")
                sel_cash = sc2.selectbox("Каса / Устройство", list(cash_opts.keys()), key=f"ca_{doc_idx}")
                sel_partner = sc3.selectbox("Доставчик (автоматично или по избор)", p_names if p_names else ["Няма"], index=default_p_idx, key=f"pa_{doc_idx}")
                st.session_state["processed_docs"][doc_idx]["selected_partner_id"] = partner_opts.get(sel_partner)
                st.session_state["processed_docs"][doc_idx]["selected_store_id"] = store_opts.get(sel_store)
                st.session_state["processed_docs"][doc_idx]["selected_cash_id"] = cash_opts.get(sel_cash)

                if st.button(f"Запиши Фактура {doc_no_label} като ЧЕРНОВА в I-CASH", key=f"send_ic_{doc_idx}"):
                    try:
                        res_ic = st.session_state["icash_client"].create_delivery_draft(
                            df=edited_df,
                            store_id=store_opts.get(sel_store),
                            cash_id=cash_opts.get(sel_cash),
                            partner_id=partner_opts.get(sel_partner),
                            doc_number=str(doc_no_label)
                        )
                        st.success(f"Успешно създадена чернова в I-CASH! ID: {res_ic.get('delivery_id')} | Вкарани редове: {res_ic.get('added_count')}")
                        if res_ic.get("skipped"):
                            st.warning(f"Пропуснати редове: {res_ic.get('skipped')}")
                    except Exception as e:
                        st.error(f"Грешка при запис в I-CASH: {e}")

    # Бутон за масово записване на всички документи наведнъж
    if "icash_client" in st.session_state and len(st.session_state["processed_docs"]) > 1:
        st.markdown("---")
        if st.button(f"Запиши ВСИЧКИ {len(st.session_state['processed_docs'])} фактури като отделни ЧЕРНОВИ в I-CASH", type="primary"):
            for doc_idx, doc in enumerate(st.session_state["processed_docs"]):
                doc_no_label = doc.get("doc_number") or doc.get("filename")
                try:
                    res_ic = st.session_state["icash_client"].create_delivery_draft(
                        df=doc["df"],
                        store_id=doc.get("selected_store_id", 1),
                        cash_id=doc.get("selected_cash_id", 2),
                        partner_id=doc.get("selected_partner_id"),
                        doc_number=str(doc_no_label)
                    )
                    st.success(f"Фактура {doc_no_label}: Чернова ID {res_ic.get('delivery_id')} ({res_ic.get('added_count')} реда)")
                except Exception as e:
                    st.error(f"Грешка при Фактура {doc_no_label}: {e}")
