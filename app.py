import io
import os
import re
import json
import time
import base64
import requests
import pandas as pd
import streamlit as st
from PIL import Image
from google import genai
from google.genai import types
from icash_api import ICashClient

st.set_page_config(page_title="Импорт на фактури към I-CASH", layout="wide")
st.title("Автоматичен импорт на фактури към I-CASH")

# --- КОНФИГУРАЦИЯ И SECRETS ---
GEMINI_API_KEY = st.secrets.get("GEMINI_API_KEY", os.environ.get("GEMINI_API_KEY", ""))
GITHUB_TOKEN = st.secrets.get("GITHUB_TOKEN", os.environ.get("GITHUB_TOKEN", ""))
GITHUB_REPO = st.secrets.get("GITHUB_REPO", os.environ.get("GITHUB_REPO", "sa9026mm/fakturi-import"))

ICASH_URL = st.secrets.get("ICASH_URL", "https://v4.icash.bg/clientapi/v1")
ICASH_API_KEY = st.secrets.get("ICASH_API_KEY", "")
ICASH_SECRET_KEY = st.secrets.get("ICASH_SECRET_KEY", "")
ICASH_WAREHOUSE_ID = st.secrets.get("ICASH_WAREHOUSE_ID", "")
ICASH_USER_ID = st.secrets.get("ICASH_USER_ID", "2")
ICASH_STORE_ID = st.secrets.get("ICASH_STORE_ID", "1")
ICASH_CASH_REGISTER_ID = st.secrets.get("ICASH_CASH_REGISTER_ID", "1")

# --- ПОМОЩНИ ФУНКЦИИ ЗА GITHUB ПАМЕТ ---
def github_get_file(path):
    if not GITHUB_TOKEN or not GITHUB_REPO:
        return None, None
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github.v3+json"}
    r = requests.get(url, headers=headers, timeout=15)
    if r.status_code == 200:
        data = r.json()
        content = base64.b64decode(data["content"]).decode("utf-8")
        return content, data["sha"]
    return None, None

def github_save_file(path, content_str, message="Update via FakturiApp"):
    if not GITHUB_TOKEN or not GITHUB_REPO:
        return False, "Липсва GITHUB_TOKEN в Secrets"
    _, sha = github_get_file(path)
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github.v3+json"}
    payload = {
        "message": message,
        "content": base64.b64encode(content_str.encode("utf-8")).decode("utf-8"),
    }
    if sha:
        payload["sha"] = sha
    r = requests.put(url, headers=headers, json=payload, timeout=15)
    if r.status_code in (200, 201):
        return True, "Запазено успешно в GitHub"
    return False, f"GitHub грешка ({r.status_code}): {r.text}"

def load_rules():
    if "rules_text" not in st.session_state:
        gh_rules, _ = github_get_file("rules.txt")
        if gh_rules is not None:
            st.session_state["rules_text"] = gh_rules
        elif os.path.exists("rules.txt"):
            with open("rules.txt", "r", encoding="utf-8") as f:
                st.session_state["rules_text"] = f.read()
        else:
            st.session_state["rules_text"] = ""
    return st.session_state["rules_text"]

def load_learned_mappings():
    if "learned_map" not in st.session_state:
        gh_map, _ = github_get_file("learned_mappings.json")
        if gh_map:
            try:
                st.session_state["learned_map"] = json.loads(gh_map)
            except Exception:
                st.session_state["learned_map"] = {}
        elif os.path.exists("learned_mappings.json"):
            try:
                with open("learned_mappings.json", "r", encoding="utf-8") as f:
                    st.session_state["learned_map"] = json.load(f)
            except Exception:
                st.session_state["learned_map"] = {}
        else:
            st.session_state["learned_map"] = {}
    return st.session_state["learned_map"]

# --- НОМЕНКЛАТУРА И ПОЧИСТВАНЕ НА ИМЕНА ---
CYR_TO_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z",
    "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p",
    "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch",
    "ш": "sh", "щ": "sht", "ъ": "a", "ь": "y", "ю": "yu", "я": "ya"
}

def normalize_text(txt):
    s = str(txt or "").lower().strip()
    s = re.sub(r"[/\\(\[].*?[\)/\\]]", " ", s)
    s = re.sub(r"\b[xх*]\s*\d+\b", " ", s)
    s = re.sub(r"(\d+[.,]?\d*)\s*(л|l)\b", lambda m: f" {int(round(float(m.group(1).replace(',', '.')) * 1000))}мл ", s)
    s = re.sub(r"(\d+[.,]?\d*)\s*(кг|kg)\b", lambda m: f" {int(round(float(m.group(1).replace(',', '.')) * 1000))}гр ", s)
    s = re.sub(r"(\d+)\s*(мл|ml)\b", r" \1мл ", s)
    s = re.sub(r"(\d+)\s*(гр|г|g)\b", r" \1гр ", s)
    s = re.sub(r"[^a-zа-я0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()

def to_latin(txt):
    return "".join(CYR_TO_LAT.get(ch, ch) for ch in txt.lower())

def load_nomenclature(uploaded_file=None):
    df = None
    if uploaded_file is not None:
        name = uploaded_file.name.lower()
        if name.endswith(".csv"):
            df = pd.read_csv(uploaded_file)
        else:
            df = pd.read_excel(uploaded_file)
    elif os.path.exists("nomenklatura.xls"):
        df = pd.read_excel("nomenklatura.xls")
    elif os.path.exists("nomenklatura.xlsx"):
        df = pd.read_excel("nomenklatura.xlsx")
    elif os.path.exists("nomenklatura.csv"):
        df = pd.read_csv("nomenklatura.csv")

    if df is None or df.empty:
        return pd.DataFrame(columns=["art_no", "name", "norm", "lat", "tokens"])

    cols = {str(c).strip().lower(): c for c in df.columns}
    art_col = None
    name_col = None
    for k, orig in cols.items():
        if any(w in k for w in ["арт", "номер", "код", "id", "inventory"]):
            if art_col is None:
                art_col = orig
        if any(w in k for w in ["наименование", "име", "артикул", "стока", "name"]):
            if name_col is None and orig != art_col:
                name_col = orig

    if art_col is None:
        art_col = df.columns[0]
    if name_col is None:
        name_col = df.columns[1] if len(df.columns) > 1 else df.columns[0]

    records = []
    for _, row in df.iterrows():
        raw_art = row.get(art_col)
        raw_name = row.get(name_col)
        if pd.isna(raw_name) or str(raw_name).strip() == "":
            continue
        art_str = ""
        if not pd.isna(raw_art):
            try:
                art_str = str(int(float(str(raw_art).strip())))
            except Exception:
                art_str = str(raw_art).strip()
        name_str = str(raw_name).strip()
        norm = normalize_text(name_str)
        lat = to_latin(norm)
        tokens = set(norm.split()) | set(lat.split())
        records.append({
            "art_no": art_str,
            "name": name_str,
            "norm": norm,
            "lat": lat,
            "tokens": tokens
        })
    return pd.DataFrame(records)

def get_top_candidates(raw_item_name, nom_df, top_k=18):
    if nom_df.empty:
        return []
    norm_q = normalize_text(raw_item_name)
    lat_q = to_latin(norm_q)
    q_tokens = [t for t in (set(norm_q.split()) | set(lat_q.split())) if len(t) >= 2]
    if not q_tokens:
        return []

    size_tokens = {t for t in q_tokens if re.match(r"^\d+(мл|гр|ml|gr)$", t)}
    scored = []
    for idx, row in nom_df.iterrows():
        t_set = row["tokens"]
        overlap = sum(2 if len(t) >= 4 else 1 for t in q_tokens if t in t_set)
        if overlap == 0:
            continue
        if size_tokens and (size_tokens & t_set):
            overlap += 3
        scored.append((overlap, row["art_no"], row["name"]))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [{"art_no": a, "name": n, "score": s} for s, a, n in scored[:top_k]]

# --- PYTHON ЧИСТО УМНОЖЕНИЕ САМО ЗА ГРУПОВИ ОПАКОВКИ (КУТИЯ / ЧУВАЛ / ДИСПЛЕЙ) ---
def extract_bulk_box_multiplier(raw_name):
    txt = str(raw_name or "").upper()
    m = re.search(
        r"[/\(]\s*(\d{1,3})\s*(?:БР\.?|ШТ\.?)?\s*(?:КУТИЯ|КУТ\.?|ЧУВАЛ|ЧУВ\.?|ДИСПЛЕЙ|КАШОН)\b",
        txt,
    )
    if m:
        val = int(m.group(1))
        if 2 <= val <= 200:
            return val
    return 1

def apply_bulk_pack_conversion(raw_name, qty, net_price, gross_price, net_total):
    mult = extract_bulk_box_multiplier(raw_name)
    if mult <= 1 or qty <= 0 or net_price <= 0:
        return qty, net_price, gross_price
    # Прилагаме умножението само ако фактурата е таксувала на кутия/чувал (т.е. количеството е малко)
    if qty <= 15:
        new_qty = round(qty * mult, 4)
        new_net_price = round(net_price / mult, 6)
        new_gross_price = round(gross_price / mult, 6) if gross_price > 0 else round(new_net_price * 1.2, 6)
        return new_qty, new_net_price, new_gross_price
    return qty, net_price, gross_price

# --- ПОДГОТОВКА НА ФАЙЛ ЗА GEMINI ---
def prepare_file_part(uploaded_file):
    data = uploaded_file.getvalue()
    mime = uploaded_file.type or ""
    name = uploaded_file.name.lower()
    if mime == "application/pdf" or name.endswith(".pdf"):
        return types.Part.from_bytes(data=data, mime_type="application/pdf")

    img = Image.open(io.BytesIO(data))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    max_dim = 2200
    if max(img.size) > max_dim:
        ratio = max_dim / float(max(img.size))
        new_size = (int(img.size[0] * ratio), int(img.size[1] * ratio))
        img = img.resize(new_size, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")

def detect_currency(parsed):
    curr = str(parsed.get("currency", "")).upper().strip()
    ev = str(parsed.get("currency_evidence", "")).lower()
    if any(w in ev for w in ["евро", "euro", "eur", "ц.", "цент"]):
        return "EUR"
    if curr in ("EUR", "BGN", "USD"):
        return curr
    return "EUR"

# --- ЧЕТЕНЕ НА ФАКТУРА С GEMINI PRO ---
def extract_invoice_with_gemini(client, file_part, model_name):
    prompt = """Ти си експерт счетоводител и OCR система за български фактури.
Прочети таблицата със стоки и обобщените суми от фактурата БУКВАЛНО, ред по ред, както са отпечатани на документа.

КРИТИЧНИ ПРАВИЛА ЗА ЧЕТЕНЕ:
1. НИКОГА не прехвърляй стойности или количества от един ред на друг ред. Ако на даден хоризонтален ред клетките за единична цена и стойност са ПРАЗНИ (промоция / бонус / 0.00), запиши unit_price_no_vat = 0.0 и net_line_total = 0.0 за този ред, а за следващия ред прочети неговите собствени числа.
2. Преписвай quantity, unit_price_no_vat и net_line_total ТОЧНО както са написани на реда във фактурата (НЕ умножавай и НЕ дели числата сам).
3. Прочети от долната част на фактурата общата "Данъчна основа" (сумата без ДДС преди начисляване на ДДС) в полето subtotal_no_vat.
4. Провери валутата от текста "Словом" и от сумите (ако пише "евро" или "ц.", currency е "EUR").

Върни САМО валиден JSON обект със следната структура:
{
  "supplier_name": "Име на доставчика",
  "supplier_eik": "ЕИК без BG",
  "doc_number": "Номер на фактурата",
  "doc_date": "YYYY-MM-DD",
  "currency": "EUR или BGN",
  "currency_evidence": "текст от реда Словом или валутата",
  "subtotal_no_vat": 0.00,
  "total_with_vat": 0.00,
  "items": [
    {
      "raw_name": "Точното наименование от фактурата",
      "quantity": 0.0,
      "unit_price_no_vat": 0.0,
      "unit_price_with_vat": 0.0,
      "net_line_total": 0.0,
      "vat_rate": 20.0
    }
  ]
}"""

    models_chain = [model_name]
    for fallback in ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.0-flash"]:
        if fallback not in models_chain:
            models_chain.append(fallback)

    last_err = None
    for m in models_chain:
        for attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model=m,
                    contents=[file_part, prompt],
                    config=types.GenerateContentConfig(
                        temperature=0.0,
                        response_mime_type="application/json",
                    ),
                )
                txt = resp.text.strip()
                txt = re.sub(r"^```json\s*", "", txt)
                txt = re.sub(r"\s*```$", "", txt)
                return json.loads(txt), m
            except Exception as e:
                last_err = e
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Грешка при връзка с Gemini API: {last_err}")

# --- МАЧВАНЕ НА АРТИКУЛИ С НОМЕНКЛАТУРАТА ---
def match_items_with_nomenclature(client, items, nom_df, learned_map, rules_text, model_name):
    if nom_df.empty:
        return [("", "") for _ in items]

    results = [None] * len(items)
    unresolved_indices = []
    candidates_per_idx = {}

    for i, it in enumerate(items):
        raw_name = str(it.get("raw_name", "")).strip()
        if raw_name in learned_map:
            saved = learned_map[raw_name]
            results[i] = (str(saved.get("art_no", "")), str(saved.get("name", "")))
            continue

        cands = get_top_candidates(raw_name, nom_df, top_k=18)
        candidates_per_idx[i] = cands
        if not cands:
            results[i] = ("", "")
        else:
            unresolved_indices.append(i)

    if not unresolved_indices:
        return results

    batch_payload = []
    for idx in unresolved_indices:
        batch_payload.append({
            "index": idx,
            "invoice_item": items[idx].get("raw_name", ""),
            "candidates": [{"art_no": c["art_no"], "name": c["name"]} for c in candidates_per_idx[idx]]
        })

    match_prompt = f"""Ти си асистент за свързване на артикули от фактура с вътрешна номенклатура.
Специални правила от потребителя:
{rules_text}

ПРАВИЛА:
1. За всеки елемент избери най-точния кандидат от неговия списък candidates.
2. Ако в фактурата има под-вариант (напр. "Силвър" при бира Хайнекен), но в candidates НЯМА отделен запис за този под-вариант, избери базовия артикул от същата марка, опаковка и разфасовка (напр. Бира Хайнекен 500мл. Стъкло).
3. Ако няма подходящ кандидат, върни празни низове "" за art_no и name.

Входни данни:
{json.dumps(batch_payload, ensure_ascii=False)}

Върни САМО валиден JSON списък от обекти:
[{{"index": 0, "art_no": "123", "name": "Име от номенклатурата"}}]"""

    try:
        resp = client.models.generate_content(
            model="gemini-2.5-flash" if "pro" in model_name else model_name,
            contents=match_prompt,
            config=types.GenerateContentConfig(
                temperature=0.0,
                response_mime_type="application/json",
            ),
        )
        txt = re.sub(r"^```json\s*|\s*```$", "", resp.text.strip())
        matched_list = json.loads(txt)
        by_idx = {int(entry["index"]): entry for entry in matched_list if "index" in entry}
        for idx in unresolved_indices:
            if idx in by_idx:
                results[idx] = (str(by_idx[idx].get("art_no", "")).strip(), str(by_idx[idx].get("name", "")).strip())
            else:
                top_c = candidates_per_idx[idx][0]
                results[idx] = (top_c["art_no"], top_c["name"])
    except Exception:
        for idx in unresolved_indices:
            top_c = candidates_per_idx[idx][0]
            results[idx] = (top_c["art_no"], top_c["name"])

    return [r if r is not None else ("", "") for r in results]

def find_best_supplier(suppliers, eik, name):
    clean_eik = re.sub(r"\D", "", str(eik or ""))
    if clean_eik:
        for s in suppliers:
            s_eik = re.sub(r"\D", "", str(s.get("ContragentTaxNum", "") or s.get("ContragentVatNum", "")))
            if s_eik and clean_eik == s_eik:
                return s
    norm_name = normalize_text(name)
    if norm_name:
        for s in suppliers:
            if norm_name in normalize_text(s.get("ContragentName", "")):
                return s
    return None

# --- СТРАНИЧНО МЕНЮ ---
rules_text = load_rules()
learned_map = load_learned_mappings()

with st.sidebar:
    st.header("Настройки")
    user_api_key = st.text_input("Google Gemini API Key", value=GEMINI_API_KEY, type="password")
    selected_model = st.selectbox(
        "AI модел за четене на фактури",
        options=["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.0-flash"],
        index=0
    )

    st.divider()
    st.subheader("1. Номенклатура")
    nom_upload = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    nom_df = load_nomenclature(nom_upload)
    if not nom_df.empty:
        st.info(f"Използва се локален nomenklatura.xls ({len(nom_df)} артикула)")
    else:
        st.warning("Няма заредена номенклатура.")

    st.divider()
    st.subheader("2. Специални правила (Памет)")
    edited_rules = st.text_area("Правила за съответствия и изключения:", value=rules_text, height=130)
    if st.button("Запиши правилата завинаги"):
        st.session_state["rules_text"] = edited_rules
        with open("rules.txt", "w", encoding="utf-8") as f:
            f.write(edited_rules)
        ok, msg = github_save_file("rules.txt", edited_rules, "Update rules.txt")
        if ok:
            st.success(msg)
        else:
            st.warning(f"Записано локално ({msg})")

    st.divider()
    st.subheader("3. Връзка с I-CASH (Чернова)")
    icash_enabled = st.checkbox("Активна връзка с I-CASH API", value=bool(ICASH_API_KEY and ICASH_SECRET_KEY))

# --- КАЧВАНЕ НА ФАКТУРИ ---
uploaded_docs = st.file_uploader(
    "Качете снимки или PDF на фактури (може и няколко наведнъж)",
    type=["jpg", "jpeg", "png", "pdf"],
    accept_multiple_files=True
)

if uploaded_docs:
    if not user_api_key:
        st.error("Моля, въведете Google Gemini API Key в лявото меню.")
        st.stop()

    client = genai.Client(api_key=user_api_key)
    file_sig = tuple((f.name, f.size, selected_model) for f in uploaded_docs)

    if st.session_state.get("last_file_sig") != file_sig:
        extracted_docs = []
        with st.spinner("Разчитане на фактурите с Gemini Pro..."):
            for idx_f, up_f in enumerate(uploaded_docs):
                part = prepare_file_part(up_f)
                parsed, used_model = extract_invoice_with_gemini(client, part, selected_model)
                items = parsed.get("items", [])
                matches = match_items_with_nomenclature(client, items, nom_df, learned_map, edited_rules, used_model)

                rows_data = []
                for it, (art_no, art_name) in zip(items, matches):
                    raw_name = str(it.get("raw_name", "")).strip()
                    raw_qty = float(it.get("quantity", 0) or 0)
                    net_p = float(it.get("unit_price_no_vat", 0) or 0)
                    gross_p = float(it.get("unit_price_with_vat", 0) or 0)
                    net_tot = float(it.get("net_line_total", 0) or 0)
                    vat_r = float(it.get("vat_rate", 20) or 20)

                    if net_p <= 0 and gross_p > 0:
                        net_p = round(gross_p / (1 + vat_r / 100.0), 6)
                    if gross_p <= 0 and net_p > 0:
                        gross_p = round(net_p * (1 + vat_r / 100.0), 4)

                    # Чисто Python преизчисление само за групови опаковки (КУТИЯ / ЧУВАЛ / ДИСПЛЕЙ)
                    final_qty, final_net_p, final_gross_p = apply_bulk_pack_conversion(
                        raw_name, raw_qty, net_p, gross_p, net_tot
                    )

                    rows_data.append({
                        "Артикул": art_name,
                        "Kоличество": final_qty,
                        "Доставна цена с ДДС": round(final_gross_p, 4),
                        "Доставна цена без ДДС": round(final_net_p, 4),
                        "Артикулен номер": art_no,
                        "_Проверка (Фактура -> Номенклатура)": raw_name,
                    })

                extracted_docs.append({
                    "filename": up_f.name,
                    "used_model": used_model,
                    "supplier_name": parsed.get("supplier_name", ""),
                    "supplier_eik": parsed.get("supplier_eik", ""),
                    "doc_number": str(parsed.get("doc_number", "")).strip(),
                    "doc_date": str(parsed.get("doc_date", "")).strip(),
                    "currency": detect_currency(parsed),
                    "subtotal_no_vat": float(parsed.get("subtotal_no_vat", 0) or 0),
                    "df": pd.DataFrame(rows_data)
                })

        st.session_state["extracted_docs"] = extracted_docs
        st.session_state["last_file_sig"] = file_sig

    extracted_docs = st.session_state.get("extracted_docs", [])
    total_docs = len(extracted_docs)

    for doc_idx, doc in enumerate(extracted_docs):
        st.subheader(f"Документ {doc_idx + 1}/{total_docs}: Фактура No {doc['doc_number']} ({doc['filename']})")
        st.caption(
            f"Валута: {doc['currency']} | Модел: {doc['used_model']} | "
            f"Разпознат доставчик: {doc['supplier_name']} | ЕИК: {doc['supplier_eik']}"
        )

        df_current = doc["df"]

        # --- БЪРЗО ОБУЧЕНИЕ ---
        with st.expander("Бързо обучение в номенклатурата и запомняне занапред:", expanded=True):
            c1, c2, c3 = st.columns([3, 3, 1.5])
            with c1:
                row_options = [
                    f"Ред {i+1}: {r['_Проверка (Фактура -> Номенклатура)']}"
                    for i, r in df_current.iterrows()
                ]
                sel_row_label = st.selectbox("1. Избери ред от фактурата", row_options, key=f"sel_row_{doc_idx}")
                sel_row_idx = row_options.index(sel_row_label) if row_options else 0
            with c2:
                search_q = st.text_input("2. Търси по име или Арт No", key=f"search_nom_{doc_idx}")
                filtered_nom = nom_df
                if search_q.strip():
                    sq = search_q.strip().lower()
                    filtered_nom = nom_df[
                        nom_df["name"].str.lower().str.contains(sq, na=False) |
                        nom_df["art_no"].str.lower().str.contains(sq, na=False)
                    ]
                nom_choices = [f"{r['art_no']} - {r['name']}" for _, r in filtered_nom.head(100).iterrows()]
                sel_nom_choice = st.selectbox("Избери артикул", nom_choices, key=f"sel_nom_{doc_idx}")
            with c3:
                st.write("")
                st.write("")
                if st.button("Приложи и запомни", key=f"btn_learn_{doc_idx}"):
                    if sel_nom_choice and len(df_current) > sel_row_idx:
                        chosen_art, chosen_name = sel_nom_choice.split(" - ", 1)
                        raw_inv_name = df_current.at[sel_row_idx, "_Проверка (Фактура -> Номенклатура)"]
                        df_current.at[sel_row_idx, "Артикулен номер"] = chosen_art.strip()
                        df_current.at[sel_row_idx, "Артикул"] = chosen_name.strip()
                        st.session_state["extracted_docs"][doc_idx]["df"] = df_current

                        learned_map[raw_inv_name] = {"art_no": chosen_art.strip(), "name": chosen_name.strip()}
                        st.session_state["learned_map"] = learned_map
                        json_str = json.dumps(learned_map, ensure_ascii=False, indent=2)
                        with open("learned_mappings.json", "w", encoding="utf-8") as f:
                            f.write(json_str)
                        github_save_file("learned_mappings.json", json_str, f"Learn mapping: {raw_inv_name}")
                        st.rerun()

        # --- РЕДАКТИРУЕМА ТАБЛИЦА ---
        edited_df = st.data_editor(
            df_current,
            num_rows="dynamic",
            use_container_width=True,
            key=f"editor_{doc_idx}"
        )
        st.session_state["extracted_docs"][doc_idx]["df"] = edited_df

        # --- СЧЕТОВОДНА ПРОВЕРКА ---
        calc_net_sum = round(
            float((edited_df["Kоличество"].fillna(0) * edited_df["Доставна цена без ДДС"].fillna(0)).sum()),
            2
        )
        inv_sub = round(doc["subtotal_no_vat"], 2)
        if inv_sub > 0:
            diff = round(calc_net_sum - inv_sub, 2)
            if abs(diff) <= 0.05:
                st.success(f"Счетоводна проверка: Сборът без ДДС ({calc_net_sum:.2f} {doc['currency']}) съвпада 100% с данъчната основа на фактурата ({inv_sub:.2f} {doc['currency']}).")
            else:
                st.error(f"Счетоводна проверка: Има разлика от {diff:+.2f} {doc['currency']}! Сбор от таблицата: {calc_net_sum:.2f} {doc['currency']} | Данъчна основа по фактура: {inv_sub:.2f} {doc['currency']}")

        # --- ЕКСПОРТ И I-CASH ---
        col_exp, col_icash = st.columns([1.5, 2.5])
        with col_exp:
            export_cols = ["Артикул", "Kоличество", "Доставна цена с ДДС", "Доставна цена без ДДС", "Артикулен номер"]
            excel_buf = io.BytesIO()
            edited_df[export_cols].to_excel(excel_buf, index=False)
            st.download_button(
                label=f"Изтегли Import_{doc['doc_number'] or doc_idx+1}.xlsx",
                data=excel_buf.getvalue(),
                file_name=f"Import_{doc['doc_number'] or doc_idx+1}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"dl_{doc_idx}"
            )

        with col_icash:
            if icash_enabled:
                if st.button(f"Изпрати в I-CASH като чернова (Документ № {doc['doc_number']})", key=f"icash_btn_{doc_idx}"):
                    with st.spinner("Свързване с I-CASH..."):
                        ic = ICashClient(
                            ICASH_URL, ICASH_API_KEY, ICASH_SECRET_KEY,
                            ICASH_WAREHOUSE_ID, ICASH_USER_ID
                        )
                        ok_login, login_data = ic.login()
                        if not ok_login:
                            st.error(f"Грешка при вход в I-CASH: {login_data}")
                        else:
                            suppliers = ic.get_suppliers()
                            matched_sup = find_best_supplier(suppliers, doc["supplier_eik"], doc["supplier_name"])
                            sup_id = matched_sup["ContragentID"] if matched_sup else None
                            rows_list = edited_df.to_dict(orient="records")
                            ok_op, op_res = ic.create_draft_delivery(
                                store_id=ICASH_STORE_ID,
                                cash_register_id=ICASH_CASH_REGISTER_ID,
                                contragent_id=sup_id,
                                doc_number=doc["doc_number"],
                                rows=rows_list,
                                doc_date=doc["doc_date"]
                            )
                            if ok_op:
                                st.success(
                                    f"Създадена чернова № {op_res['OperationID']} в I-CASH! "
                                    f"Добавени редове: {op_res['added_count']}."
                                )
                                if op_res.get("skipped"):
                                    st.warning("Пропуснати редове: " + ", ".join(op_res["skipped"]))
                            else:
                                st.error(op_res)
