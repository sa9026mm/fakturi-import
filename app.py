import io
import json
import os
import re
import time
import base64
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

import pandas as pd
import streamlit as st
from PIL import Image
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

from icash_api import ICashClient

st.set_page_config(
    page_title="Импорт на фактури -> I-CASH",
    page_icon="🧾",
    layout="wide",
    initial_sidebar_state="expanded",
)

RULES_FILE = "rules.txt"
DEFAULT_NOMEN_FILES = ["nomenklatura.xls", "nomenklatura.xlsx"]


def get_secret(key: str, default: str = "") -> str:
    try:
        if key in st.secrets:
            return str(st.secrets[key]).strip()
    except Exception:
        pass
    return os.environ.get(key, default).strip()


def load_rules() -> str:
    if os.path.exists(RULES_FILE):
        try:
            with open(RULES_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            pass
    return ""


def save_rules_local(rules_text: str) -> None:
    with open(RULES_FILE, "w", encoding="utf-8") as f:
        f.write(rules_text.strip() + "\n")


def save_rules_to_github(rules_text: str) -> tuple[bool, str]:
    token = get_secret("GITHUB_TOKEN")
    if not token:
        return False, "Липсва GITHUB_TOKEN в Secrets."
    repo = get_secret("GITHUB_REPO", "sa9026mm/fakturi-import")
    branch = get_secret("GITHUB_BRANCH", "main")
    api_url = f"https://api.github.com/repos/{repo}/contents/{RULES_FILE}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "fakturi-import-app",
    }

    sha = None
    try:
        req = urllib.request.Request(f"{api_url}?ref={branch}", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            sha = data.get("sha")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return False, f"GitHub грешка при четене ({e.code}): {e.reason}"
    except Exception as e:
        return False, f"Грешка при връзка с GitHub: {e}"

    content_b64 = base64.b64encode((rules_text.strip() + "\n").encode("utf-8")).decode("utf-8")
    payload: Dict[str, Any] = {
        "message": "Update rules.txt via Streamlit app",
        "content": content_b64,
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha

    try:
        req = urllib.request.Request(
            api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status in (200, 201):
                return True, "Запазено завинаги в GitHub!"
            return False, f"Неочакван статус от GitHub: {resp.status}"
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8")
        except Exception:
            pass
        return False, f"Грешка при запис в GitHub: HTTP Error {e.code}: {e.reason} {err_body[:120]}"
    except Exception as e:
        return False, f"Грешка при запис в GitHub: {e}"


@st.cache_data(show_spinner=False)
def load_nomenclature(file_bytes: Optional[bytes] = None, filename: str = "") -> pd.DataFrame:
    df = None
    if file_bytes is not None:
        buf = io.BytesIO(file_bytes)
        if filename.lower().endswith(".csv"):
            df = pd.read_csv(buf)
        else:
            df = pd.read_excel(buf)
    else:
        for path in DEFAULT_NOMEN_FILES:
            if os.path.exists(path):
                df = pd.read_excel(path)
                break
    if df is None or df.empty:
        return pd.DataFrame(columns=["code", "name", "barcode", "sell_price"])

    cols = list(df.columns)
    code_col = cols[0]
    name_col = cols[1] if len(cols) > 1 else cols[0]
    barcode_col = None
    sell_col = None

    for c in cols:
        cl = str(c).lower().strip()
        if any(k in cl for k in ["код", "арт", "номер", "code", "id"]):
            if code_col == cols[0]:
                code_col = c
        if any(k in cl for k in ["наименование", "име", "артикул", "стока", "name"]):
            name_col = c
        if any(k in cl for k in ["баркод", "barcode", "ean"]):
            barcode_col = c
        if any(k in cl for k in ["продаж", "цена", "price", "ддс"]):
            if sell_col is None:
                sell_col = c

    out = pd.DataFrame()
    out["code"] = df[code_col].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    out["name"] = df[name_col].astype(str).str.strip()
    out["barcode"] = df[barcode_col].astype(str).str.strip().replace("nan", "") if barcode_col else ""
    out["sell_price"] = pd.to_numeric(df[sell_col], errors="coerce").fillna(0.0) if sell_col else 0.0
    out = out[out["code"].notna() & (out["code"] != "") & (out["code"] != "nan")].drop_duplicates(subset=["code"]).reset_index(drop=True)
    return out


def normalize_for_prompt(text: str) -> str:
    t = str(text or "").strip()
    t = re.sub(r"^\d{5,8}\s+", "", t)
    t = re.sub(r"/\s*(?:12|20|24|30|48)\s*$", "", t)
    replacements = [
        (r"\bВА\s+Б\.", "Бисквити "),
        (r"\bВ-ЛА\b", "Вафла"),
        (r"\bВ\.НАЯ\b", "Вафла Ная"),
        (r"\bПР\s+", "Престиж "),
        (r"\bБ-С\b", "Бисквити"),
        (r"\bТЕЧ\.ШОКОЛАД\b", "Течен шоколад"),
        (r"\bКСИКСО\b", "Хихо XIXO"),
        (r"\bХЕЛЛ\b", "Хел HELL"),
        (r"\bАЙС КОФИ\b", "Хел Кафе Ice Coffee"),
        (r"\bМОНСТЪР\b", "Monster Монстър"),
        (r"\bФЮЗТИЙ\b", "Fuzetea Фюзтий"),
        (r"\bЧИЗИ\b", "Чизи Chizi Cheezy"),
        (r"\bЮЛКЕР\b", "Юлкер Ulker"),
        (r"\bЛОТО\b", "Лото Lotto"),
    ]
    for pat, rep in replacements:
        t = re.sub(pat, rep, t, flags=re.IGNORECASE)
    return t.strip()


class ExtractedRow(BaseModel):
    row_no: int = Field(description="Пореден номер на реда от фактурата (1, 2, 3...)")
    raw_name: str = Field(description="Точното наименование на артикула от фактурата")
    barcode: str = Field(default="", description="Баркод ако е изписан на реда, иначе празен низ")
    printed_qty: float = Field(description="Количеството точно както е отпечатано в колоната за количество на фактурата")
    pack_multiplier: int = Field(
        default=1,
        description="Брой единични бройки в стек/кашон САМО когато фактурата се отчита в стекове/кашони (напр. 1 стек с /X 6/ или /X 12/ или /X 24/ и цената на реда е за целия стек). Ако фактурата е вече в единични бройки (напр. при (10/k) но количеството е 2 или 10 бр. и цената е за 1 брой), сложи 1.",
    )
    unit_price_on_invoice: float = Field(description="Единичната цена без ДДС отпечатана на реда (или 0 ако е 100% отстъпка / бонус)")
    line_total_no_vat: float = Field(description="Крайната сума/стойност без ДДС на този ред (след отстъпки, 0 ако има 100% отстъпка или редът отдолу вади 100% търговска отстъпка)")
    is_bonus_zero: bool = Field(default=False, description="True ако редът е бонус/подарък, има 100% отстъпка или редът под него изважда 100% търговска отстъпка и крайната стойност е 0.00")


class ExtractedInvoice(BaseModel):
    supplier_name: str = Field(default="", description="Името на фирмата ДОСТАВЧИК (издател на фактурата). НИКОГА не слагай купувача СТЕО 17 ЕООД!")
    supplier_eik: str = Field(default="", description="ЕИК/Булстат на ДОСТАВЧИКА (издателя). НИКОГА не слагай 205840843!")
    invoice_number: str = Field(default="", description="Номер на фактурата / документа")
    rows: List[ExtractedRow] = Field(default_factory=list, description="ВСИЧКИ редове със стоки от фактурата от 1 до последния ред преди общата сума")


class MatchedItem(BaseModel):
    row_no: int = Field(description="Пореден номер на реда от списъка")
    matched_code: str = Field(description="Точният артикулен код от номенклатурата или празен низ ако няма подходящ")


class MatchedResult(BaseModel):
    matches: List[MatchedItem] = Field(default_factory=list)


def get_gemini_client() -> genai.Client:
    api_key = get_secret("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Липсва GEMINI_API_KEY в Secrets!")
    return genai.Client(api_key=api_key)


def prepare_image_bytes(file_bytes: bytes, max_dim: int = 1500) -> bytes:
    img = Image.open(io.BytesIO(file_bytes))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    elif img.mode == "L":
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_dim:
        scale = max_dim / float(max(w, h))
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=88, optimize=True)
    return out.getvalue()


def call_gemini_structured(
    client: genai.Client,
    contents: Any,
    schema: Any,
    models: List[str],
    temperature: float = 0.0,
) -> tuple[Any, str]:
    last_err = None
    for model_name in models:
        for attempt in range(2):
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
                if resp.parsed is not None:
                    return resp.parsed, model_name
                if resp.text:
                    return schema.model_validate_json(resp.text), model_name
            except Exception as e:
                last_err = e
                err_s = str(e)
                if "429" in err_s or "RESOURCE_EXHAUSTED" in err_s or "503" in err_s or "504" in err_s:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                break
    raise RuntimeError(f"AI грешка: {last_err}")


def apply_business_rules(
    extracted: ExtractedInvoice,
    code_to_name: Dict[str, str],
    matched_map: Dict[int, str],
    rules_text: str,
) -> pd.DataFrame:
    records = []
    for r in extracted.rows:
        code = str(matched_map.get(r.row_no, "") or "").strip()
        if code not in code_to_name:
            code = ""

        qty = float(r.printed_qty or 0.0)
        mult = int(r.pack_multiplier or 1)
        if mult < 1:
            mult = 1
        unit_price = float(r.unit_price_on_invoice or 0.0)
        line_total = float(r.line_total_no_vat or 0.0)

        # Проверка дали редът е бонус / 100% отстъпка
        if r.is_bonus_zero or (line_total == 0.0 and unit_price == 0.0):
            if mult > 1 and qty > 0:
                qty = qty * mult
            unit_price = 0.0
        else:
            # Математическа самопроверка по крайната стойност на реда (line_total)
            if line_total > 0 and unit_price > 0 and qty > 0:
                # Случай А: фактурата е на стекове (напр. 3 стека x 6 = 18 бр., а ед. цена 4.525 е за 1 бутилка или за стек)
                if mult > 1:
                    expected_if_pack_price = qty * unit_price
                    expected_if_unit_price = qty * mult * unit_price
                    if abs(expected_if_pack_price - line_total) <= max(0.08, line_total * 0.02):
                        # Цената на реда е за ЦЕЛИЯ стек -> делим цената на mult и умножаваме к-вото по mult
                        qty = qty * mult
                        unit_price = unit_price / mult
                    elif abs(expected_if_unit_price - line_total) <= max(0.08, line_total * 0.02):
                        # Цената на реда вече е за 1 бутилка, само умножаваме к-вото по mult
                        qty = qty * mult
                    else:
                        # Резервно изчисление директно от line_total
                        qty = qty * mult
                        unit_price = line_total / qty
                else:
                    # Случай Б: mult == 1, проверяваме дали количеството не е разместено от съседен ред
                    expected = qty * unit_price
                    if abs(expected - line_total) > max(0.10, line_total * 0.03):
                        inferred_qty = round(line_total / unit_price)
                        if inferred_qty >= 1 and abs(inferred_qty * unit_price - line_total) <= max(0.08, line_total * 0.02):
                            qty = float(inferred_qty)
                    unit_price = line_total / qty if qty > 0 else unit_price
            elif mult > 1 and qty > 0:
                qty = qty * mult
                unit_price = unit_price / mult

        raw_lower = r.raw_name.lower()
        nom_name_lower = code_to_name.get(code, "").lower()

        # Специални правила за разфасовки и преобразуване на мерни единици
        # 1. Кафе Бианчи 1кг -> 140 бр. код 1
        if ("бианчи" in raw_lower or "bianchi" in raw_lower) and ("1кг" in raw_lower or "1 кг" in raw_lower or "1000" in raw_lower):
            if "1" in code_to_name:
                code = "1"
            qty = qty * 140.0
            unit_price = unit_price / 140.0 if unit_price > 0 else 0.0

        # 2. Мляко 1л / Mizo barista 1л -> 20 бр. код 4 (Мляко 50мл)
        elif (
            ("mizo" in raw_lower or "мизо" in raw_lower or "мляко" in raw_lower or "milk" in raw_lower)
            and any(k in raw_lower for k in ["1л", "1 л", "1.0л", "1.0 л", "1000мл", "1000 мл", "barista"])
        ) or code == "4":
            if "4" in code_to_name:
                code = "4"
            qty = qty * 20.0
            unit_price = unit_price / 20.0 if unit_price > 0 else 0.0

        # 3. Кафе Лаваца дози по 100 бр.
        elif ("лаваца" in raw_lower or "lavazza" in raw_lower) and ("дози" in raw_lower or "100" in raw_lower):
            if qty < 50:
                qty = qty * 100.0
                unit_price = unit_price / 100.0 if unit_price > 0 else 0.0

        # 4. Мед 30 бр./15 гр.
        elif "мед" in raw_lower and "30" in raw_lower:
            if qty < 30:
                qty = qty * 30.0
                unit_price = unit_price / 30.0 if unit_price > 0 else 0.0

        # 5. Сметана айриш / митрам 10 бр./14гр.
        elif ("сметана" in raw_lower or "айриш" in raw_lower or "митрам" in raw_lower) and ("10" in raw_lower):
            if qty < 50:
                qty = qty * 10.0
                unit_price = unit_price / 10.0 if unit_price > 0 else 0.0

        # Проверка за специално правило за Трапезна вода Сердика без име в номенклатурата
        if not code and "сердика" in raw_lower and "трапезна" in raw_lower and "317" in code_to_name:
            code = "317"

        records.append(
            {
                "№": r.row_no,
                "Артикул": code_to_name.get(code, ""),
                "Артикулен номер": code,
                "Количество": round(qty, 3) if qty % 1 != 0 else int(qty),
                "Доставна цена без ДДС": round(unit_price, 4),
                "_Проверка": r.raw_name,
                "_Баркод": r.barcode,
            }
        )

    return pd.DataFrame(records)


def process_single_document(
    idx: int,
    file_name: str,
    file_bytes: bytes,
    nomen_catalog_str: str,
    code_to_name: Dict[str, str],
    rules_text: str,
) -> Dict[str, Any]:
    client = get_gemini_client()
    is_pdf = file_name.lower().endswith(".pdf")

    if is_pdf:
        part = types.Part.from_bytes(data=file_bytes, mime_type="application/pdf")
    else:
        jpeg_bytes = prepare_image_bytes(file_bytes, max_dim=1500)
        part = types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg")

    extract_prompt = f"""Ти си експерт по счетоводство и разчитане на български фактури и стокови разписки.
Извлечи ВСИЧКИ редове със стоки от документа от ред 1 до последния ред преди общата сума.

КРИТИЧНИ ПРАВИЛА ПРИ ЧЕТЕНЕ:
1. ДОСТАВЧИК (supplier_name и supplier_eik): Извлечи фирмата ИЗДАТЕЛ (доставчик) на фактурата. НИКОГА не взимай купувача/получателя "СТЕО 17 ЕООД" или ЕИК "205840843"!
2. ПЪЛНОТА И ПОРЕДНОСТ: Прочети ВСЕКИ номериран ред от таблицата поред (row_no: 1, 2, 3...). Не пропускай редове по средата и не спирай преди края при повтарящи се подаръчни редове (напр. #ПОД.). Не сливай сходни артикули (напр. различни вкусове Лоакер или Чио Чипс на отделни редове).
3. КОЛИЧЕСТВО И СТЕКОВЕ (printed_qty и pack_multiplier):
   - printed_qty е числото в колоната за количество на реда.
   - Ако фактурата се отчита в СТЕКОВЕ/КАШОНИ (напр. printed_qty=3, а в името пише /X 6/ или /X 12/ или /X 24/ и сумата на реда е за 3 стека), сложи pack_multiplier=6 (или 12, 24).
   - ВАЖНО ИЗКЛЮЧЕНИЕ: Ако в името пише (10/k) като информация за опаковката (напр. при Чио Чипс), но колоната за количество вече отчита единични бройки (напр. 2 или 10 бр. и цената ~1.247 е за 1 брой), сложи pack_multiplier=1!
4. БОНУС РЕДОВЕ И 100% ОТСТЪПКА (is_bonus_zero):
   - Ако редът има "100% отстъпка" (Арт. отст % = 100.00), крайната му сума е 0.00, или веднага под него има отделен ред "100% Търг. Отстъпка" с отрицателна стойност, която нулира реда отгоре: сложи is_bonus_zero=true, line_total_no_vat=0 и НЕ добавяй реда на отстъпката като отделен артикул!
   - Ако под артикула има частична търговска отстъпка на нов ред, извади я от line_total_no_vat на артикула.
5. СТОЙНОСТ НА РЕДА (line_total_no_vat): Винаги чети крайната сума без ДДС за съответния ред (от колона Стойност / Сума), за да гарантираш, че количеството не е разместено от съседен ред при таблици с колона Партида.
"""

    extracted, used_model = call_gemini_structured(
        client=client,
        contents=[part, extract_prompt],
        schema=ExtractedInvoice,
        models=["gemini-3.1-flash-lite", "gemini-3-flash-preview"],
        temperature=0.0,
    )

    items_for_match = []
    for r in extracted.rows:
        norm_name = normalize_for_prompt(r.raw_name)
        items_for_match.append(f"Ред {r.row_no}: {norm_name} (оригинал: {r.raw_name})")
    items_block = "\n".join(items_for_match)

    match_prompt = f"""Свържи всеки ред от фактурата с най-точния артикулен код от номенклатурата.

СПЕЦИАЛНИ ПРАВИЛА ОТ ПОТРЕБИТЕЛЯ (ПРИОРИТЕТ №1):
{rules_text if rules_text else "Няма допълнителни правила."}

СТРОГИ ПРАВИЛА ЗА СВЪРЗВАНЕ:
1. Върни само съществуващ код от списъка по-долу. Ако наистина няма съвпадение, върни "".
2. ТРАНСЛИТЕРАЦИЯ: Свързвай кирилица и латиница (напр. ХЕЛЛ = Хел/HELL, КСИКСО = Хихо/XIXO, АЙС КОФИ = Хел Кафе, МОНСТЪР = Monster, ФЮЗТИЙ = Fuzetea, ЧИЗИ = Чизи/Chizi, ЛОТО = Лото/Lotto, ДЕЛОС = Делос/Delos).
3. ТОЧЕН ГРАМАЖ И ОБЕМ: Винаги спазвай милилитрите и грамажите (напр. 250мл != 500мл, 500мл/0.5л != 700мл/0.7л, 120гр != 250гр).
4. ЧИСТ ВКУС СРЕЩУ ОВКУСЕН: Ако на фактурата пише само "ВОДКА ФЛИРТ 0.5л", свържи я с чиста Водка Флирт 500мл, НИКОГА с овкусена (зелена ябълка, праскова и др.).
5. ЗАБРАНА ЗА НЕСВЪРЗАНИ КАТЕГОРИИ: Никога не свързвай храни/бисквити/солени крекери с шоколад, вестници, списания или нехранителни стоки.

АРТИКУЛИ ОТ ФАКТУРАТА:
{items_block}

ПЪЛНА НОМЕНКЛАТУРА (Код: Име):
{nomen_catalog_str}
"""

    matched_res, _ = call_gemini_structured(
        client=client,
        contents=match_prompt,
        schema=MatchedResult,
        models=["gemini-3.1-flash-lite", "gemini-3-flash-preview"],
        temperature=0.0,
    )

    matched_map = {m.row_no: m.matched_code for m in matched_res.matches}
    df_result = apply_business_rules(extracted, code_to_name, matched_map, rules_text)

    return {
        "index": idx,
        "file_name": file_name,
        "supplier_name": extracted.supplier_name,
        "supplier_eik": extracted.supplier_eik,
        "invoice_number": extracted.invoice_number,
        "model": used_model,
        "df": df_result,
    }


def build_export_df(df_display: pd.DataFrame, supplier_name: str, invoice_number: str) -> pd.DataFrame:
    out = pd.DataFrame()
    out["Артикул"] = df_display["Артикул"]
    out["Артикулен номер"] = df_display["Артикулен номер"]
    out["Количество"] = df_display["Количество"]
    out["Доставна цена без ДДС"] = df_display["Доставна цена без ДДС"]
    out["Доставчик"] = supplier_name
    out["Номер на документ"] = invoice_number
    out["Баркод"] = df_display["_Баркод"] if "_Баркод" in df_display.columns else ""
    out["Отстъпка %"] = 0.0
    out["ДДС %"] = 20.0
    out["Склад"] = get_secret("ICASH_STOCK_ID", "20956")
    out["Забележка"] = ""
    out["Оригинално име от фактура"] = df_display["_Проверка"]
    return out


def match_supplier_id(partners: List[Dict[str, Any]], supplier_name: str, supplier_eik: str) -> Optional[int]:
    if not partners:
        return None
    eik_clean = re.sub(r"\D", "", str(supplier_eik or ""))
    if eik_clean:
        for p in partners:
            p_eik = re.sub(r"\D", "", str(p.get("eik") or p.get("bulstat") or p.get("vat_number") or ""))
            if p_eik and eik_clean in p_eik:
                return int(p["id"])
    name_clean = re.sub(r"[^а-яa-z0-9\s]", " ", str(supplier_name or "").lower()).strip()
    tokens = [w for w in name_clean.split() if len(w) > 2 and w not in ("оод", "еоод", "еад", "ет", "сд")]
    if tokens:
        best_id = None
        best_score = 0
        for p in partners:
            p_name = str(p.get("name") or "").lower()
            score = sum(1 for t in tokens if t in p_name)
            if score > best_score:
                best_score = score
                best_id = int(p["id"])
        if best_score > 0:
            return best_id
    return None


def send_invoice_to_icash(
    client: ICashClient,
    df_doc: pd.DataFrame,
    partner_id: int,
    invoice_number: str,
) -> tuple[bool, str]:
    items = []
    skipped = 0
    for _, row in df_doc.iterrows():
        code = str(row.get("Артикулен номер", "")).strip()
        qty = float(row.get("Количество", 0) or 0)
        price = float(row.get("Доставна цена без ДДС", 0) or 0)
        if not code or qty <= 0:
            skipped += 1
            continue
        items.append(
            {
                "product_code": code,
                "quantity": qty,
                "price": price,
            }
        )
    if not items:
        return False, "Няма валидни редове с попълнен Артикулен номер и Количество > 0."

    res = client.create_purchase_draft(
        partner_id=partner_id,
        items=items,
        document_number=invoice_number or "",
    )
    if isinstance(res, dict) and res.get("success"):
        op_id = res.get("operation_id") or res.get("id") or ""
        warn_list = res.get("warnings") or []
        msg = f"Създадена чернова № {op_id} ({len(items)} артикула)."
        if skipped:
            msg += f" Пропуснати без код: {skipped}."
        if warn_list:
            msg += " Предупреждения: " + "; ".join(str(w) for w in warn_list[:3])
        return True, msg
    err = res.get("error") if isinstance(res, dict) else str(res)
    return False, f"Грешка от I-CASH: {err}"


# --- SIDEBAR ---
with st.sidebar:
    st.header("⚙️ Настройки")

    st.subheader("1. Номенклатура")
    uploaded_nomen = st.file_uploader("Качи нов XLS/XLSX/CSV (по желание)", type=["xls", "xlsx", "csv"], key="nomen_up")
    if uploaded_nomen is not None:
        df_nomen = load_nomenclature(uploaded_nomen.getvalue(), uploaded_nomen.name)
    else:
        df_nomen = load_nomenclature()

    st.success(f"Заредени {len(df_nomen)} артикула от номенклатурата.")

    st.subheader("2. Специални правила (Памет)")
    if "rules_text" not in st.session_state:
        st.session_state["rules_text"] = load_rules()

    edited_rules = st.text_area(
        "Правила за разпознаване:",
        value=st.session_state["rules_text"],
        height=180,
        key="rules_editor",
    )
    if st.button("💾 Запази правилата завинаги", use_container_width=True):
        st.session_state["rules_text"] = edited_rules
        save_rules_local(edited_rules)
        ok, gh_msg = save_rules_to_github(edited_rules)
        if ok:
            st.success(gh_msg)
        else:
            st.warning(f"Запазено локално. {gh_msg}")

    st.divider()
    st.subheader("3. Връзка с I-CASH")
    icash_api_key = get_secret("ICASH_API_KEY")
    icash_secret_key = get_secret("ICASH_SECRET_KEY")
    icash_stock_id = get_secret("ICASH_STOCK_ID", "20956")
    icash_user_id = get_secret("ICASH_USER_ID", "2")
    icash_base_url = get_secret("ICASH_BASE_URL", "https://api.icash.bg/api/v1")

    if st.button("🔌 Свържи се с I-CASH", use_container_width=True):
        if not icash_api_key or not icash_secret_key:
            st.error("Липсват ICASH_API_KEY или ICASH_SECRET_KEY в Secrets.")
        else:
            try:
                client = ICashClient(
                    api_key=icash_api_key,
                    secret_key=icash_secret_key,
                    warehouse_id=int(icash_stock_id),
                    user_id=int(icash_user_id),
                    base_url=icash_base_url,
                )
                partners = client.fetch_partners()
                st.session_state["icash_client"] = client
                st.session_state["icash_partners"] = partners or []
                st.success(f"Успешна връзка с I-CASH! ({len(st.session_state['icash_partners'])} доставчика)")
            except Exception as e:
                st.error(f"Грешка при вход: {e}")

    if "icash_client" in st.session_state:
        st.info(f"Активна връзка с I-CASH (Склад: {icash_stock_id})")


# --- MAIN AREA ---
st.title("🧾 Автоматичен импорт на фактури към I-CASH")

if df_nomen.empty:
    st.error("Не е намерена номенклатура! Качете nomenklatura.xls в GitHub или в лявото меню.")
    st.stop()

code_to_name: Dict[str, str] = dict(zip(df_nomen["code"], df_nomen["name"]))
name_to_code: Dict[str, str] = dict(zip(df_nomen["name"], df_nomen["code"]))
nomen_options: List[str] = [""] + [f"{r['code']} | {r['name']}" for _, r in df_nomen.iterrows()]
nomen_catalog_str: str = "\n".join(f"{r['code']}: {r['name']}" for _, r in df_nomen.iterrows())

uploaded_files = st.file_uploader(
    "Качете една или няколко фактури / стокови разписки (JPG, PNG, PDF):",
    type=["jpg", "jpeg", "png", "webp", "pdf"],
    accept_multiple_files=True,
)

if uploaded_files and st.button("🚀 Генерирай файлове за импорт", type="primary"):
    t0 = time.time()
    status_box = st.status(f"Паралелна обработка на {len(uploaded_files)} документа...", expanded=True)
    results_by_idx: Dict[int, Dict[str, Any]] = {}
    errors: List[str] = []

    max_workers = min(4, len(uploaded_files))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                process_single_document,
                i,
                uf.name,
                uf.getvalue(),
                nomen_catalog_str,
                code_to_name,
                st.session_state.get("rules_text", ""),
            ): (i, uf.name)
            for i, uf in enumerate(uploaded_files)
        }
        for fut in as_completed(futures):
            i, fname = futures[fut]
            try:
                res = fut.result()
                results_by_idx[i] = res
                status_box.write(f"✅ Готов документ {i + 1}/{len(uploaded_files)}: **{fname}** ({len(res['df'])} реда)")
            except Exception as e:
                errors.append(f"❌ **{fname}**: {e}")
                status_box.write(f"❌ Грешка при **{fname}**: {e}")

    ordered_docs = [results_by_idx[i] for i in sorted(results_by_idx.keys())]
    st.session_state["processed_docs"] = ordered_docs
    elapsed = round(time.time() - t0, 1)
    status_box.update(
        label=f"Готово! Обработени {len(ordered_docs)} от {len(uploaded_files)} документа за {elapsed} сек.",
        state="complete" if not errors else "error",
    )

docs: List[Dict[str, Any]] = st.session_state.get("processed_docs", [])

if docs:
    partners_list: List[Dict[str, Any]] = st.session_state.get("icash_partners", [])
    partner_labels = ["— Избери доставчик —"] + [
        f"{p.get('name', '')} (ЕИК: {p.get('eik') or p.get('bulstat') or ''}) [ID:{p.get('id')}]"
        for p in partners_list
    ]
    partner_label_to_id = {
        f"{p.get('name', '')} (ЕИК: {p.get('eik') or p.get('bulstat') or ''}) [ID:{p.get('id')}]": int(p["id"])
        for p in partners_list
    }

    selected_partner_ids: Dict[int, Optional[int]] = {}

    for doc_idx, doc in enumerate(docs):
        st.divider()
        header_col1, header_col2 = st.columns([3, 2])
        with header_col1:
            st.subheader(f"📄 Документ {doc_idx + 1}/{len(docs)}: {doc['file_name']}")
            st.caption(
                f"Доставчик: **{doc['supplier_name'] or 'Неразпознат'}** | "
                f"ЕИК: **{doc['supplier_eik'] or '—'}** | "
                f"Документ №: **{doc['invoice_number'] or '—'}** | "
                f"Модел: `{doc['model']}`"
            )

        with header_col2:
            if partners_list:
                auto_id = match_supplier_id(partners_list, doc["supplier_name"], doc["supplier_eik"])
                default_idx = 0
                if auto_id is not None:
                    for idx_opt, lbl in enumerate(partner_labels):
                        if lbl.endswith(f"[ID:{auto_id}]"):
                            default_idx = idx_opt
                            break
                chosen_partner_lbl = st.selectbox(
                    "Доставчик в I-CASH:",
                    options=partner_labels,
                    index=default_idx,
                    key=f"partner_sel_{doc_idx}",
                )
                selected_partner_ids[doc_idx] = partner_label_to_id.get(chosen_partner_lbl)
            else:
                selected_partner_ids[doc_idx] = None

        df_curr: pd.DataFrame = doc["df"]

        # Бързо обучение на правило за ред от таблицата
        with st.expander("🧠 Бързо обучение: свържи артикул от фактурата завинаги", expanded=False):
            c1, c2, c3 = st.columns([2, 3, 1])
            row_choices = [f"№ {r['№']} | {r['_Проверка']}" for _, r in df_curr.iterrows()]
            chosen_row_str = c1.selectbox("Ред от фактурата:", row_choices, key=f"learn_row_{doc_idx}")
            chosen_nom_str = c2.selectbox("Точен артикул от номенклатурата:", nomen_options, key=f"learn_nom_{doc_idx}")
            if c3.button("✅ Приложи и запомни", key=f"learn_btn_{doc_idx}", use_container_width=True):
                if chosen_row_str and chosen_nom_str:
                    r_no = int(chosen_row_str.split("|")[0].replace("№", "").strip())
                    nom_code, nom_name = chosen_nom_str.split(" | ", 1)
                    raw_txt = df_curr.loc[df_curr["№"] == r_no, "_Проверка"].values[0]

                    df_curr.loc[df_curr["№"] == r_no, "Артикулен номер"] = nom_code.strip()
                    df_curr.loc[df_curr["№"] == r_no, "Артикул"] = nom_name.strip()
                    st.session_state["processed_docs"][doc_idx]["df"] = df_curr

                    new_rule = f'- "{raw_txt}" -> Арт № {nom_code.strip()} ({nom_name.strip()})'
                    curr_rules = st.session_state.get("rules_text", "")
                    if new_rule not in curr_rules:
                        updated_rules = (curr_rules + "\n" + new_rule).strip()
                        st.session_state["rules_text"] = updated_rules
                        save_rules_local(updated_rules)
                        ok, gh_msg = save_rules_to_github(updated_rules)
                        if ok:
                            st.success(f"Приложено и {gh_msg}")
                        else:
                            st.warning(f"Приложено локално. {gh_msg}")
                    st.rerun()

        display_cols = ["№", "Артикул", "Артикулен номер", "Количество", "Доставна цена без ДДС", "_Проверка"]
        table_height = max(180, (len(df_curr) + 1) * 35 + 15)

        edited_df = st.data_editor(
            df_curr[display_cols],
            use_container_width=True,
            height=table_height,
            hide_index=True,
            disabled=["№"],
            column_config={
                "№": st.column_config.NumberColumn("№", width="small"),
                "Артикул": st.column_config.TextColumn("Артикул", width="large"),
                "Артикулен номер": st.column_config.TextColumn("Артикулен номер", width="small"),
                "Количество": st.column_config.NumberColumn("Количество", format="%.3f", width="small"),
                "Доставна цена без ДДС": st.column_config.NumberColumn("Доставна цена без ДДС", format="%.4f", width="medium"),
                "_Проверка": st.column_config.TextColumn("_Проверка", width="large"),
            },
            key=f"editor_{doc_idx}",
        )

        # Синхронизиране при ръчна промяна на Артикулен номер в таблицата
        for i_r in range(len(edited_df)):
            new_c = str(edited_df.iloc[i_r]["Артикулен номер"] or "").strip()
            if new_c in code_to_name and not edited_df.iloc[i_r]["Артикул"]:
                edited_df.iloc[i_r, edited_df.columns.get_loc("Артикул")] = code_to_name[new_c]

        for col_c in display_cols:
            df_curr[col_c] = edited_df[col_c].values
        st.session_state["processed_docs"][doc_idx]["df"] = df_curr

        btn_col1, btn_col2 = st.columns([1, 1])
        export_df = build_export_df(df_curr, doc["supplier_name"], doc["invoice_number"])
        excel_buf = io.BytesIO()
        with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
            export_df.to_excel(writer, index=False, sheet_name="Import")

        with btn_col1:
            st.download_button(
                label=f"📥 Изтегли Excel ({doc['invoice_number'] or doc['file_name']})",
                data=excel_buf.getvalue(),
                file_name=f"{doc['invoice_number'] or doc['file_name']}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"dl_{doc_idx}",
                use_container_width=True,
            )

        with btn_col2:
            if "icash_client" in st.session_state:
                if st.button(f"📤 Изпрати като ЧЕРНОВА в I-CASH (Документ {doc_idx + 1})", key=f"send_{doc_idx}", use_container_width=True):
                    pid = selected_partner_ids.get(doc_idx)
                    if not pid:
                        st.error("Изберете доставчик от падащото меню горе вдясно!")
                    else:
                        with st.spinner("Създаване на чернова в I-CASH..."):
                            ok, msg = send_invoice_to_icash(
                                st.session_state["icash_client"],
                                df_curr,
                                pid,
                                doc["invoice_number"],
                            )
                            if ok:
                                st.success(msg)
                            else:
                                st.error(msg)

    # Масово записване на всички фактури в I-CASH с един клик
    if len(docs) >= 2 and "icash_client" in st.session_state:
        st.divider()
        if st.button(f"🚀 Запиши ВСИЧКИ {len(docs)} фактури като отделни ЧЕРНОВИ в I-CASH", type="primary", use_container_width=True):
            icash_cl: ICashClient = st.session_state["icash_client"]
            with st.spinner(f"Създаване на {len(docs)} отделни чернови в I-CASH..."):
                for doc_idx, doc in enumerate(docs):
                    pid = selected_partner_ids.get(doc_idx)
                    if not pid:
                        st.error(f"Документ {doc_idx + 1} ({doc['file_name']}): Липсва избран доставчик.")
                        continue
                    ok, msg = send_invoice_to_icash(
                        icash_cl,
                        doc["df"],
                        pid,
                        doc["invoice_number"],
                    )
                    if ok:
                        st.success(f"Документ {doc_idx + 1} ({doc['file_name']}): {msg}")
                    else:
                        st.error(f"Документ {doc_idx + 1} ({doc['file_name']}): {msg}")
