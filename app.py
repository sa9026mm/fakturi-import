import io
import json
import os
import re
import time
import unicodedata
from datetime import datetime

import pandas as pd
import requests
import streamlit as st
from google import genai
from google.genai import types
from PIL import Image

from icash_api import ICashClient

st.set_page_config(page_title="Автоматичен импорт на фактури към I-CASH", layout="wide")

RULES_FILE = "custom_rules.txt"
NOMENCLATURE_FILE = "nomenklatura.xls"
MAPPING_FILE = "learned_mappings.json"

DEFAULT_RULES = """- Всички разфасовки 3л на Шато Карнобат влизат под Арт № 10.
- Всички сортове Вино Сайкъл 750мл влизат под Арт № 18.
- Трапезна вода Сердика"""


def load_rules() -> str:
    if os.path.exists(RULES_FILE):
        try:
            with open(RULES_FILE, "r", encoding="utf-8") as f:
                txt = f.read().strip()
                if txt:
                    return txt
        except Exception:
            pass
    return DEFAULT_RULES


def save_rules(text: str) -> None:
    with open(RULES_FILE, "w", encoding="utf-8") as f:
        f.write(text.strip() + "\n")


def load_learned_mappings() -> dict:
    if os.path.exists(MAPPING_FILE):
        try:
            with open(MAPPING_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def save_learned_mappings(mappings: dict) -> None:
    with open(MAPPING_FILE, "w", encoding="utf-8") as f:
        json.dump(mappings, f, ensure_ascii=False, indent=2)


def push_to_github(file_path: str, commit_message: str) -> tuple[bool, str]:
    token = st.secrets.get("GITHUB_TOKEN", "")
    repo = st.secrets.get("GITHUB_REPO", "")
    branch = st.secrets.get("GITHUB_BRANCH", "main")
    if not token or not repo:
        return False, "Липсват GITHUB_TOKEN или GITHUB_REPO в Secrets."

    url = f"https://api.github.com/repos/{repo}/contents/{file_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        sha = None
        get_resp = requests.get(url, headers=headers, params={"ref": branch}, timeout=15)
        if get_resp.status_code == 200:
            sha = get_resp.json().get("sha")

        import base64
        with open(file_path, "rb") as f:
            b64_content = base64.b64encode(f.read()).decode("utf-8")

        payload = {
            "message": commit_message,
            "content": b64_content,
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha

        put_resp = requests.put(url, headers=headers, json=payload, timeout=20)
        if put_resp.status_code in (200, 201):
            return True, "Успешно записано в GitHub."
        return False, f"GitHub грешка ({put_resp.status_code}): {put_resp.text[:200]}"
    except Exception as e:
        return False, f"Грешка при връзка с GitHub: {e}"


def normalize_text(text: str) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).lower()
    s = re.sub(r"[/\\]x\s*\d+\s*[/\\]?", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"[/\\]х\s*\d+\s*[/\\]?", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"[^a-zа-я0-9.,]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def extract_size_tokens(text: str) -> set:
    s = normalize_text(text)
    tokens = set()
    for m in re.finditer(r"(\d+(?:[.,]\d+)?)\s*(мл|ml|л|l|гр|г|g|кг|kg)\b", s):
        num = float(m.group(1).replace(",", "."))
        unit = m.group(2)
        if unit in ("л", "l"):
            tokens.add(f"{int(round(num * 1000))}ml")
        elif unit in ("мл", "ml"):
            tokens.add(f"{int(round(num))}ml")
        elif unit in ("кг", "kg"):
            tokens.add(f"{int(round(num * 1000))}g")
        elif unit in ("гр", "г", "g"):
            tokens.add(f"{int(round(num))}g")
    return tokens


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

    if df is None or df.empty:
        return pd.DataFrame(columns=["Артикулен номер", "Артикул", "_norm", "_words", "_sizes"])

    col_map = {}
    for c in df.columns:
        cl = str(c).strip().lower()
        if any(k in cl for k in ["артикулен номер", "арт. №", "арт №", "код", "inventory", "номер", "id"]):
            if "Артикулен номер" not in col_map.values():
                col_map[c] = "Артикулен номер"
        elif any(k in cl for k in ["артикул", "наименование", "име", "name", "стока"]):
            if "Артикул" not in col_map.values():
                col_map[c] = "Артикул"

    df = df.rename(columns=col_map)
    if "Артикулен номер" not in df.columns and len(df.columns) >= 2:
        df["Артикулен номер"] = df.iloc[:, 0]
    if "Артикул" not in df.columns and len(df.columns) >= 2:
        df["Артикул"] = df.iloc[:, 1]

    df = df[["Артикулен номер", "Артикул"]].dropna(subset=["Артикулен номер", "Артикул"]).copy()
    df["Артикулен номер"] = df["Артикулен номер"].astype(str).str.replace(r"\.0$", "", regex=True).str.strip()
    df["Артикул"] = df["Артикул"].astype(str).str.strip()
    df["_norm"] = df["Артикул"].apply(normalize_text)
    df["_words"] = df["_norm"].apply(lambda x: set(w for w in x.split() if len(w) >= 2))
    df["_sizes"] = df["Артикул"].apply(extract_size_tokens)
    return df.reset_index(drop=True)


def get_top_candidates(raw_name: str, nom_df: pd.DataFrame, top_k: int = 18) -> list[dict]:
    if nom_df.empty:
        return []
    q_norm = normalize_text(raw_name)
    q_words = set(w for w in q_norm.split() if len(w) >= 2)
    q_sizes = extract_size_tokens(raw_name)

    scored = []
    for idx, row in nom_df.iterrows():
        c_words = row["_words"]
        c_sizes = row["_sizes"]
        overlap = len(q_words & c_words)
        if overlap == 0 and not (q_sizes & c_sizes):
            continue
        score = overlap * 3.0
        if q_sizes and c_sizes:
            if q_sizes & c_sizes:
                score += 4.0
            else:
                score -= 2.5
        if q_norm and row["_norm"] and (q_norm in row["_norm"] or row["_norm"] in q_norm):
            score += 5.0
        scored.append((score, idx))

    scored.sort(key=lambda x: x[0], reverse=True)
    res = []
    for _, idx in scored[:top_k]:
        r = nom_df.iloc[idx]
        res.append({"art_no": r["Артикулен номер"], "name": r["Артикул"]})
    return res


def prepare_file_part(uploaded_file, max_size: int = 2200) -> types.Part:
    raw_bytes = uploaded_file.getvalue()
    mime = uploaded_file.type or ""
    name = uploaded_file.name.lower()

    if mime == "application/pdf" or name.endswith(".pdf"):
        return types.Part.from_bytes(data=raw_bytes, mime_type="application/pdf")

    img = Image.open(io.BytesIO(raw_bytes))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_size:
        scale = max_size / float(max(w, h))
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")


def detect_currency(parsed: dict) -> str:
    ev = str(parsed.get("currency_evidence", "")).lower()
    cur = str(parsed.get("currency", "")).upper().strip()
    if any(k in ev for k in ["eur", "евро", "euro", "ц.", "цента"]):
        return "EUR"
    if cur in ("EUR", "BGN"):
        return cur
    return "EUR"


def apply_bulk_pack_conversion(raw_name: str, qty: float, unit_price_no_vat: float, line_total_no_vat: float) -> tuple[float, float]:
    """
    Преизчислява количеството и доставната цена само когато в текста изрично има
    групова опаковка с брой вътре (напр. '/ 25 БР. КУТИЯ', '/ 20 БР. чувал', 'кашон', 'дисплей')
    и цената на фактурата е за цялата опаковка, а не за 1 бройка.
    """
    if qty <= 0 or unit_price_no_vat <= 0:
        return qty, unit_price_no_vat

    text = str(raw_name)
    m = re.search(
        r"(?:/|\\|\(|\b)(\d{1,3})\s*(?:бр\.?|бройки|пак\.?)\s*(?:кутия|кут\.?|чувал|кашон|дисплей|стек)",
        text,
        flags=re.IGNORECASE,
    )
    if not m:
        m = re.search(
            r"(?:кутия|кут\.?|чувал|кашон|дисплей)\s*(?:/|\\|:|-|\b)\s*(\d{1,3})\s*(?:бр\.?|бройки)?",
            text,
            flags=re.IGNORECASE,
        )
    if not m:
        return qty, unit_price_no_vat

    pack_size = int(m.group(1))
    if pack_size <= 1 or pack_size > 200:
        return qty, unit_price_no_vat

    # Проверка дали количеството във фактурата е в опаковки (обикновено малко цяло число)
    # и единичната цена без ДДС е достатъчно висока за цяла опаковка
    per_piece_price = unit_price_no_vat / pack_size
    if qty <= 25 and per_piece_price >= 0.03:
        new_qty = round(qty * pack_size, 4)
        new_price = round(unit_price_no_vat / pack_size, 6)
        return new_qty, new_price

    return qty, unit_price_no_vat


def extract_invoice_with_gemini(client: genai.Client, file_part: types.Part, preferred_model: str) -> tuple[dict | None, str, str]:
    prompt = """Ти си прецизен счетоводен OCR асистент за български фактури.
Прочети внимателно прикачения документ (снимка или PDF на фактура) и извлечи данните в чист JSON формат.

КРИТИЧНИ ПРАВИЛА ЗА ТАБЛИЦАТА НА АРТИКУЛИТЕ:
1. Чети всеки ред СТРОГО ХОРИЗОНТАЛНО. НИКОГА не прехвърляй количество, единична цена или стойност от долен или горен ред върху празни клетки!
2. Ако даден ред е промоция/бонус и клетките за единична цена и стойност на същия хоризонтален ред са празни, запиши unit_price_no_vat: 0.0 и line_total_no_vat: 0.0, като запазиш точното количество на този ред.
3. Преписвай количеството (qty) и единичната цена без ДДС (unit_price_no_vat) БУКВАЛНО както са отпечатани на реда във фактурата (без да ги умножаваш или делиш наум).
4. Извлечи общата 'Данъчна основа' (сумата без ДДС преди начисляване на 20% ДДС) от обобщението в долната част на фактурата в полето subtotal_no_vat.
5. Провери валутата от текста 'Словом' и символите до сумите (ако пише 'евро' или 'EUR', currency = 'EUR').

Върни САМО валиден JSON със следната структура:
{
  "supplier_name": "Име на доставчика",
  "supplier_eik": "9 или 13 цифрен ЕИК/ДДС номер",
  "doc_number": "Номер на фактурата (само цифри)",
  "doc_date": "Дата на фактурата (YYYY-MM-DD)",
  "currency": "EUR или BGN",
  "currency_evidence": "Точен цитат от реда Словом или валутата",
  "subtotal_no_vat": 0.00,
  "vat_amount": 0.00,
  "total_with_vat": 0.00,
  "items": [
    {
      "raw_name": "Точното наименование от реда във фактурата",
      "qty": 0.0,
      "unit_price_no_vat": 0.0,
      "line_total_no_vat": 0.0,
      "vat_rate": 20.0
    }
  ]
}"""

    fallback_chain = []
    for m in [preferred_model, "gemini-2.5-pro", "gemini-2.5-flash", "gemini-3-flash-preview"]:
        if m and m not in fallback_chain:
            fallback_chain.append(m)

    last_err = ""
    for model_name in fallback_chain:
        attempts = 2 if "pro" in model_name else 2
        for attempt in range(attempts):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[file_part, prompt],
                    config=types.GenerateContentConfig(
                        temperature=0.0,
                        response_mime_type="application/json",
                    ),
                )
                raw_text = (response.text or "").strip()
                if raw_text.startswith("```"):
                    raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
                    raw_text = re.sub(r"\s*```$", "", raw_text)
                parsed = json.loads(raw_text)
                return parsed, model_name, ""
            except Exception as e:
                last_err = str(e)
                if any(code in last_err for code in ["503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "overloaded"]):
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if "404" in last_err or "NOT_FOUND" in last_err:
                    break
                time.sleep(1.0)

    return None, "", last_err


def match_items_with_gemini(
    client: genai.Client,
    items: list[dict],
    nom_df: pd.DataFrame,
    rules_text: str,
    learned_mappings: dict,
) -> list[dict]:
    if not items:
        return []

    results = [None] * len(items)
    to_query = []

    nom_by_art = dict(zip(nom_df["Артикулен номер"], nom_df["Артикул"]))

    for idx, it in enumerate(items):
        raw_name = str(it.get("raw_name", "")).strip()
        norm_key = normalize_text(raw_name)
        if norm_key in learned_mappings:
            saved = learned_mappings[norm_key]
            art_no = str(saved.get("art_no", "")).strip()
            art_name = nom_by_art.get(art_no, saved.get("name", ""))
            if art_no and art_name:
                results[idx] = {"art_no": art_no, "name": art_name}
                continue

        candidates = get_top_candidates(raw_name, nom_df, top_k=18)
        to_query.append({
            "index": idx,
            "raw_name": raw_name,
            "candidates": candidates,
        })

    if not to_query:
        return results

    prompt = f"""Ти си експерт по стокова номенклатура в български магазин.
Свържи всеки артикул от фактурата с най-точния артикул от подадените кандидати от номенклатурата.

СПЕЦИАЛНИ ПРАВИЛА ОТ ПОТРЕБИТЕЛЯ (СПАЗВАЙ ГИ С ПРИОРИТЕТ):
{rules_text}

ПРАВИЛА ЗА СЪОТВЕТСТВИЕ:
1. Съобразявай марката, разфасовката (мл, л, гр, кг) и вида опаковка (стъклена бутилка, кен, ПВЦ).
2. Ако във фактурата има под-вариант (напр. 'СИЛВЪР ХАЙНЕКЕН 0.5 Л. СТЪКЛО'), първо търси такъв конкретен вариант сред кандидатите. Ако в номенклатурата НЯМА такъв отделен под-вариант, избери базовия артикул от същата марка, вид опаковка и разфасовка (напр. 'Бира Хайнекен 500мл. Стъкло').
3. Не смесвай различни разфасовки (напр. 330мл с 500мл), освен ако специалните правила горе не го изискват изрично.
4. Ако нито един кандидат не съответства разумно, върни празни низове "".

ВХОДНИ ДАННИ:
{json.dumps(to_query, ensure_ascii=False)}

Върни САМО JSON списък от обекти:
[
  {{"index": 0, "art_no": "Артикулен номер", "name": "Точно име от номенклатурата"}}
]"""

    matched_map = {}
    for m_name in ["gemini-2.5-flash", "gemini-3-flash-preview", "gemini-2.5-pro"]:
        try:
            resp = client.models.generate_content(
                model=m_name,
                contents=[prompt],
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    response_mime_type="application/json",
                ),
            )
            txt = (resp.text or "").strip()
            if txt.startswith("```"):
                txt = re.sub(r"^```(?:json)?\s*", "", txt)
                txt = re.sub(r"\s*```$", "", txt)
            arr = json.loads(txt)
            if isinstance(arr, list):
                for entry in arr:
                    i = entry.get("index")
                    a_no = str(entry.get("art_no", "")).strip()
                    a_nm = str(entry.get("name", "")).strip()
                    if a_no in nom_by_art:
                        a_nm = nom_by_art[a_no]
                    matched_map[i] = {"art_no": a_no, "name": a_nm}
                break
        except Exception:
            time.sleep(0.8)

    for q in to_query:
        idx = q["index"]
        if idx in matched_map and matched_map[idx].get("art_no"):
            results[idx] = matched_map[idx]
        elif q["candidates"]:
            results[idx] = {"art_no": "", "name": ""}
        else:
            results[idx] = {"art_no": "", "name": ""}

    return results


def find_best_supplier(suppliers: list[dict], eik: str, name: str) -> dict | None:
    if not suppliers:
        return None
    clean_eik = re.sub(r"\D", "", str(eik or ""))
    if clean_eik:
        for s in suppliers:
            s_tax = re.sub(r"\D", "", str(s.get("ContragentTaxNum", "")))
            s_vat = re.sub(r"\D", "", str(s.get("ContragentVatNum", "")))
            if clean_eik and (clean_eik == s_tax or clean_eik == s_vat):
                return s

    q_words = set(w for w in normalize_text(name).split() if len(w) >= 3 and w not in ("оод", "еоод", "ад", "еад", "ет", "сд"))
    if q_words:
        best_s = None
        best_score = 0
        for s in suppliers:
            s_words = set(w for w in normalize_text(s.get("ContragentName", "")).split() if len(w) >= 3)
            overlap = len(q_words & s_words)
            if overlap > best_score:
                best_score = overlap
                best_s = s
        if best_score > 0:
            return best_s
    return None


# --- SIDEBAR ---
with st.sidebar:
    st.header("Настройки")
    secret_gemini_key = st.secrets.get("GEMINI_API_KEY", "")
    api_key_input = st.text_input(
        "Google Gemini API Key",
        value=secret_gemini_key,
        type="password",
        help="Автоматично зареден от Streamlit Secrets, ако е конфигуриран.",
    )

    selected_model = st.selectbox(
        "AI модел за четене на фактури",
        options=["gemini-2.5-pro", "gemini-2.5-flash", "gemini-3-flash-preview"],
        index=0,
        help="gemini-2.5-pro е най-точен при сложни таблици; при временно натоварване приложението превключва автоматично на резервен модел.",
    )

    st.divider()
    st.subheader("1. Номенклатура")
    uploaded_nom = st.file_uploader(
        "Качете актуална номенклатура (CSV, XLS или XLSX)",
        type=["csv", "xls", "xlsx"],
        accept_multiple_files=False,
    )
    nom_df = load_nomenclature(uploaded_nom)
    if not nom_df.empty:
        st.info(f"Използва се локален nomenklatura.xls ({len(nom_df)} артикула)")
    else:
        st.warning("Няма заредена номенклатура.")

    st.divider()
    st.subheader("2. Специални правила (Памет)")
    current_rules = load_rules()
    rules_input = st.text_area(
        "Правила за съответствия и изключения:",
        value=current_rules,
        height=140,
    )
    if st.button("Запиши правилата локално", use_container_width=True):
        save_rules(rules_input)
        st.success("Правилата са записани локално.")

    if st.button("Запази завинаги в GitHub", use_container_width=True):
        save_rules(rules_input)
        ok, msg = push_to_github(RULES_FILE, "Update custom_rules.txt from app")
        if ok:
            st.success(msg)
        else:
            st.warning(msg)

    st.divider()
    st.subheader("3. Връзка с I-CASH (Чернова)")
    icash_url = st.secrets.get("ICASH_URL", "https://v4.icash.bg/clientapi/v1")
    icash_api_key = st.secrets.get("ICASH_API_KEY", "")
    icash_secret_key = st.secrets.get("ICASH_SECRET_KEY", "")
    icash_warehouse_id = st.secrets.get("ICASH_WAREHOUSE_ID", "")
    icash_user_id = st.secrets.get("ICASH_USER_ID", "2")
    icash_store_id = st.secrets.get("ICASH_STORE_ID", "1")
    icash_register_id = st.secrets.get("ICASH_CASH_REGISTER_ID", "1")

    if icash_api_key and icash_secret_key and icash_warehouse_id:
        st.success("I-CASH API е конфигуриран.")
    else:
        st.caption("Добавете ICASH ключовете в Secrets за директен импорт.")


# --- MAIN AREA ---
st.title("Автоматичен импорт на фактури към I-CASH")

uploaded_invoices = st.file_uploader(
    "Качете снимки или PDF на фактури (може и няколко наведнъж)",
    type=["jpg", "jpeg", "png", "webp", "pdf"],
    accept_multiple_files=True,
)

if not uploaded_invoices:
    st.info("Качете една или повече снимки/PDF файлове на фактури, за да започне обработката.")
    st.stop()

if not api_key_input:
    st.error("Моля, въведете Google Gemini API Key в лявото меню или в Secrets.")
    st.stop()

client = genai.Client(api_key=api_key_input.strip())
learned_mappings = load_learned_mappings()

if "parsed_docs" not in st.session_state:
    st.session_state["parsed_docs"] = {}

total_files = len(uploaded_invoices)

for file_idx, inv_file in enumerate(uploaded_invoices, start=1):
    file_sig = f"{inv_file.name}_{inv_file.size}_{selected_model}"

    if file_sig not in st.session_state["parsed_docs"]:
        with st.spinner(f"Разчитане на документ {file_idx}/{total_files}: {inv_file.name} с {selected_model}..."):
            part = prepare_file_part(inv_file, max_size=2200)
            parsed, used_model, err_msg = extract_invoice_with_gemini(client, part, selected_model)
            if parsed is None:
                st.error(
                    f"Временна грешка при връзка с Gemini API за **{inv_file.name}**. "
                    f"Опитайте отново след 5 секунди или изберете `gemini-2.5-flash` от лявото меню.\n\n"
                    f"Детайли: `{err_msg}`"
                )
                continue

            raw_items = parsed.get("items", [])
            matches = match_items_with_gemini(client, raw_items, nom_df, rules_input, learned_mappings)

            currency = detect_currency(parsed)
            rows = []
            for idx, it in enumerate(raw_items):
                raw_name = str(it.get("raw_name", "")).strip()
                raw_qty = float(it.get("qty") or 0.0)
                raw_price_no_vat = float(it.get("unit_price_no_vat") or 0.0)
                line_net = float(it.get("line_total_no_vat") or 0.0)
                vat_rate = float(it.get("vat_rate") or 20.0)

                final_qty, final_price_no_vat = apply_bulk_pack_conversion(
                    raw_name, raw_qty, raw_price_no_vat, line_net
                )
                price_with_vat = round(final_price_no_vat * (1.0 + vat_rate / 100.0), 4) if final_price_no_vat > 0 else 0.0

                m_info = matches[idx] if idx < len(matches) and matches[idx] else {"art_no": "", "name": ""}
                rows.append({
                    "Артикул": m_info.get("name", ""),
                    "Kоличество": final_qty,
                    "Доставна цена с ДДС": price_with_vat,
                    "Доставна цена без ДДС": round(final_price_no_vat, 6),
                    "Артикулен номер": m_info.get("art_no", ""),
                    "_Проверка (Фактура -> Номенклатура)": raw_name,
                })

            st.session_state["parsed_docs"][file_sig] = {
                "parsed": parsed,
                "used_model": used_model,
                "currency": currency,
                "rows": rows,
            }

    doc_state = st.session_state["parsed_docs"].get(file_sig)
    if not doc_state:
        continue

    parsed = doc_state["parsed"]
    used_model = doc_state["used_model"]
    currency = doc_state["currency"]
    doc_no = str(parsed.get("doc_number", "")).strip()
    supplier_name = str(parsed.get("supplier_name", "")).strip()
    supplier_eik = str(parsed.get("supplier_eik", "")).strip()
    subtotal_no_vat = float(parsed.get("subtotal_no_vat") or 0.0)

    st.subheader(f"Документ {file_idx}/{total_files}: Фактура No {doc_no or 'Без номер'} ({inv_file.name})")
    st.caption(
        f"Валута: {currency} | Модел: {used_model} | Разчетен доставчик: {supplier_name or 'Неизвестен'} | ЕИК: {supplier_eik or '-'}"
    )

    # Бързо обучение
    with st.container(border=True):
        st.markdown("**Бързо търсене в номенклатурата и запомняне занапред:**")
        c1, c2, c3 = st.columns([3, 3, 1.5])
        row_options = [
            f"Ред {i + 1}: {r['_Проверка (Фактура -> Номенклатура)']}"
            for i, r in enumerate(doc_state["rows"])
        ]
        with c1:
            sel_row_label = st.selectbox(
                "1. Избери ред от фактурата",
                options=row_options,
                key=f"sel_row_{file_sig}",
            )
        with c2:
            nom_options = [""] + [
                f"{r['Артикулен номер']} - {r['Артикул']}"
                for _, r in nom_df.iterrows()
            ]
            sel_nom_label = st.selectbox(
                "2. Търси по име или Арт No",
                options=nom_options,
                key=f"sel_nom_{file_sig}",
            )
        with c3:
            st.write("")
            st.write("")
            if st.button("Приложи и запомни", key=f"btn_learn_{file_sig}", use_container_width=True):
                if sel_row_label and sel_nom_label and " - " in sel_nom_label:
                    row_i = int(sel_row_label.split(":")[0].replace("Ред ", "")) - 1
                    art_no, art_name = sel_nom_label.split(" - ", 1)
                    raw_inv_name = doc_state["rows"][row_i]["_Проверка (Фактура -> Номенклатура)"]

                    doc_state["rows"][row_i]["Артикулен номер"] = art_no.strip()
                    doc_state["rows"][row_i]["Артикул"] = art_name.strip()

                    learned_mappings[normalize_text(raw_inv_name)] = {
                        "art_no": art_no.strip(),
                        "name": art_name.strip(),
                    }
                    save_learned_mappings(learned_mappings)
                    st.rerun()

    df_display = pd.DataFrame(doc_state["rows"])
    df_display.index = range(1, len(df_display) + 1)

    edited_df = st.data_editor(
        df_display,
        num_rows="dynamic",
        use_container_width=True,
        key=f"editor_{file_sig}",
    )

    # Счетоводна проверка
    calc_net_sum = 0.0
    for _, r in edited_df.iterrows():
        try:
            q = float(r.get("Kоличество") or 0.0)
            p = float(r.get("Доставна цена без ДДС") or 0.0)
            calc_net_sum += q * p
        except Exception:
            pass
    calc_net_sum = round(calc_net_sum, 2)

    if subtotal_no_vat > 0:
        diff = round(calc_net_sum - subtotal_no_vat, 2)
        if abs(diff) <= 0.03:
            st.success(
                f"Счетоводна проверка: Сборът без ДДС ({calc_net_sum:.2f} {currency}) съвпада 100% с данъчната основа на фактурата ({subtotal_no_vat:.2f} {currency})."
            )
        else:
            st.error(
                f"Счетоводна проверка: Има разлика от {diff:+.2f} {currency}! Сбор от таблицата: {calc_net_sum:.2f} {currency} | Данъчна основа по фактура: {subtotal_no_vat:.2f} {currency}"
            )

    # Бутони за експорт и I-CASH
    col_exp, col_icash = st.columns([1.2, 2])
    with col_exp:
        export_cols = ["Артикул", "Kоличество", "Доставна цена с ДДС", "Доставна цена без ДДС", "Артикулен номер"]
        out_buf = io.BytesIO()
        with pd.ExcelWriter(out_buf, engine="openpyxl") as writer:
            edited_df[export_cols].to_excel(writer, index=False, sheet_name="Import")
        st.download_button(
            label=f"Изтегли Import_{doc_no or file_idx}.xlsx",
            data=out_buf.getvalue(),
            file_name=f"Import_{doc_no or file_idx}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dl_{file_sig}",
        )

    with col_icash:
        if icash_api_key and icash_secret_key and icash_warehouse_id:
            if st.button(f"Изпрати в I-CASH (Чернова) — Фактура {doc_no}", key=f"icash_{file_sig}", type="primary"):
                with st.spinner("Изпращане към I-CASH..."):
                    try:
                        ic_client = ICashClient(
                            base_url=icash_url,
                            api_key=icash_api_key,
                            secret_key=icash_secret_key,
                            warehouse_id=icash_warehouse_id,
                            user_id=icash_user_id,
                        )
                        ok_login, login_res = ic_client.login()
                        if not ok_login:
                            st.error(f"Грешка при вход в I-CASH: {login_res}")
                        else:
                            suppliers = ic_client.get_suppliers()
                            matched_sup = find_best_supplier(suppliers, supplier_eik, supplier_name)
                            contragent_id = matched_sup.get("ContragentID") if matched_sup else None

                            ok_op, op_res = ic_client.create_draft_delivery(
                                store_id=icash_store_id,
                                cash_register_id=icash_register_id,
                                contragent_id=contragent_id,
                                doc_number=doc_no,
                                rows=edited_df.to_dict(orient="records"),
                            )
                            if ok_op:
                                sup_label = matched_sup.get("ContragentName") if matched_sup else "Ненамерен автоматично"
                                st.success(
                                    f"Създадена чернова в I-CASH! Операция № {op_res['OperationID']} | "
                                    f"Доставчик: {sup_label} | Добавени редове: {op_res['added_count']}"
                                )
                                if op_res.get("skipped"):
                                    st.warning("Пропуснати редове: " + "; ".join(op_res["skipped"]))
                            else:
                                st.error(str(op_res))
                    except Exception as e:
                        st.error(f"Грешка при връзка с I-CASH: {e}")

    st.divider()
