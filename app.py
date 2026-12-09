import io
import os
import re
import json
import time
import base64
import unicodedata
import requests
import pandas as pd
import streamlit as st
from PIL import Image
from google import genai
from google.genai import types
from icash_api import ICashClient

st.set_page_config(page_title="Автоматичен импорт на фактури към I-CASH", layout="wide")


def get_secret(key, default=""):
    try:
        return st.secrets.get(key, default)
    except Exception:
        return default


def load_local_rules():
    if os.path.exists("rules.txt"):
        with open("rules.txt", "r", encoding="utf-8") as f:
            return f.read()
    return ""


def save_local_rules(text):
    with open("rules.txt", "w", encoding="utf-8") as f:
        f.write(text)


def push_rules_to_github(text, token, repo_name, branch="main"):
    if not token or not repo_name:
        return False, "Липсва GITHUB_TOKEN или GITHUB_REPO в Secrets."
    url = f"https://api.github.com/repos/{repo_name}/contents/rules.txt"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    sha = None
    r_get = requests.get(url, headers=headers, params={"ref": branch}, timeout=15)
    if r_get.status_code == 200:
        sha = r_get.json().get("sha")

    payload = {
        "message": "Update rules.txt from FakturiApp",
        "content": base64.b64encode(text.encode("utf-8")).decode("utf-8"),
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha

    r_put = requests.put(url, headers=headers, json=payload, timeout=15)
    if r_put.status_code in (200, 201):
        return True, "Правилата са записани успешно в GitHub!"
    return False, f"Грешка при запис в GitHub ({r_put.status_code}): {r_put.text}"


def normalize_text(s):
    if s is None:
        return ""
    s = str(s).lower().strip()
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"[^a-zа-я0-9.,/\s-]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def extract_json_block(raw_text):
    if not raw_text:
        raise ValueError("Празен отговор от модела.")
    text = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    return json.loads(text)


def load_nomenclature_df(file_obj=None):
    df = None
    if file_obj is not None:
        name = file_obj.name.lower()
        if name.endswith(".csv"):
            df = pd.read_csv(file_obj)
        else:
            df = pd.read_excel(file_obj)
    elif os.path.exists("nomenklatura.xls"):
        try:
            df = pd.read_excel("nomenklatura.xls")
        except Exception:
            df = pd.read_csv("nomenklatura.xls", sep=None, engine="python")
    elif os.path.exists("nomenklatura.xlsx"):
        df = pd.read_excel("nomenklatura.xlsx")
    elif os.path.exists("nomenklatura.csv"):
        df = pd.read_csv("nomenklatura.csv")

    if df is None or df.empty:
        return pd.DataFrame(columns=["art_no", "name", "norm_name", "tokens"])

    cols = list(df.columns)
    art_col = None
    name_col = None
    for c in cols:
        cl = str(c).lower().strip()
        if art_col is None and any(k in cl for k in ["артикулен", "код", "номер", "inventory", "id", "art"]):
            art_col = c
        if name_col is None and any(k in cl for k in ["артикул", "наименование", "име", "name", "стока"]):
            if c != art_col:
                name_col = c

    if art_col is None:
        art_col = cols[0]
    if name_col is None:
        name_col = cols[1] if len(cols) > 1 else cols[0]

    records = []
    for _, row in df.iterrows():
        raw_art = row.get(art_col)
        raw_name = row.get(name_col)
        if pd.isna(raw_name) or str(raw_name).strip() == "":
            continue
        try:
            art_str = str(int(float(raw_art)))
        except Exception:
            art_str = str(raw_art).strip() if not pd.isna(raw_art) else ""
        if not art_str or art_str.lower() == "nan":
            continue
        name_str = str(raw_name).strip()
        norm = normalize_text(name_str)
        tokens = set(re.findall(r"[a-zа-я0-9]{2,}", norm))
        records.append({
            "art_no": art_str,
            "name": name_str,
            "norm_name": norm,
            "tokens": tokens,
        })
    return pd.DataFrame(records)


def apply_manual_rules_to_line(line_name, rules_text, nom_df):
    if not rules_text or nom_df.empty:
        return None
    norm_line = normalize_text(line_name)
    for raw_rule in rules_text.splitlines():
        rule = raw_rule.strip()
        if not rule or rule.startswith("#"):
            continue
        m_arrow = re.search(r"(.+?)\s*(?:->|=>|=)\s*(\d+)", rule)
        if m_arrow:
            pattern = normalize_text(m_arrow.group(1))
            target_art = m_arrow.group(2).strip()
            if pattern and pattern in norm_line:
                hit = nom_df[nom_df["art_no"] == target_art]
                if not hit.empty:
                    return hit.iloc[0]["art_no"], hit.iloc[0]["name"]
        m_art = re.search(r"арт\.?\s*№?\s*(\d+)", rule, flags=re.IGNORECASE)
        if m_art:
            target_art = m_art.group(1).strip()
            left_part = re.split(r"влизат|под\s+арт|->|=>", rule, flags=re.IGNORECASE)[0]
            left_part = re.sub(r"^-\s*всички\s+(?:разфасовки|сортове)?", "", left_part, flags=re.IGNORECASE)
            keywords = [w for w in re.findall(r"[a-zа-я0-9]{3,}", normalize_text(left_part)) if w not in {"вино", "бира", "вода", "сок", "на"}]
            if keywords and all(k in norm_line for k in keywords):
                hit = nom_df[nom_df["art_no"] == target_art]
                if not hit.empty:
                    return hit.iloc[0]["art_no"], hit.iloc[0]["name"]
    return None


def match_item_locally(line_name, nom_df):
    if nom_df.empty:
        return "", ""
    cleaned = re.sub(r"/\s*[хx]\s*\d+\s*/?", " ", str(line_name), flags=re.IGNORECASE)
    cleaned = re.sub(r"/\s*\d+\s*бр\.?\s*(?:кутия|чувал|стек|кашон|дисплей)?", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^(?:каса|официална|оранж\.?\s*кут\.?)\s+", "", cleaned.strip(), flags=re.IGNORECASE)
    norm_q = normalize_text(cleaned)
    q_tokens = set(re.findall(r"[a-zа-я0-9]{2,}", norm_q))
    if not q_tokens:
        return "", ""

    q_nums = set(re.findall(r"\d+(?:[.,]\d+)?", norm_q))
    best_score = 0.0
    best_row = None

    for _, row in nom_df.iterrows():
        t_set = row["tokens"]
        if not t_set:
            continue
        common = q_tokens.intersection(t_set)
        if not common:
            continue
        score = len(common) / max(len(q_tokens), len(t_set))
        c_nums = set(re.findall(r"\d+(?:[.,]\d+)?", row["norm_name"]))
        if q_nums and c_nums and q_nums.intersection(c_nums):
            score += 0.25
        if score > best_score:
            best_score = score
            best_row = row

    if best_row is not None and best_score >= 0.30:
        return best_row["art_no"], best_row["name"]
    return "", ""


def get_top_candidates(line_name, nom_df, top_n=12):
    if nom_df.empty:
        return []
    cleaned = re.sub(r"/\s*[хx]\s*\d+\s*/?", " ", str(line_name), flags=re.IGNORECASE)
    norm_q = normalize_text(cleaned)
    q_tokens = set(re.findall(r"[a-zа-я0-9]{2,}", norm_q))
    scored = []
    for _, row in nom_df.iterrows():
        common = len(q_tokens.intersection(row["tokens"]))
        if common > 0:
            scored.append((common, row["art_no"], row["name"]))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [(a, n) for _, a, n in scored[:top_n]]


def apply_bulk_pack_conversion(raw_name, qty, price_no_vat):
    """
    Превръща групови търговски опаковки (КУТИЯ, ЧУВАЛ, ДИСПЛЕЙ, КАШОН с изричен брой вътре,
    напр. '/ 25 БР. КУТИЯ' или '/ 20 БР. чувал') в единични бройки.
    Не пипа стандартните /Х 12/ или /Х 24/, където фактурата вече таксува на единична бройка.
    """
    if qty <= 0:
        return qty, price_no_vat
    text = str(raw_name)
    m = re.search(
        r"(?:/|\b)(\d+)\s*бр\.?\s*(?:кутия|чувал|дисплей|кашон|стек)\b",
        text,
        flags=re.IGNORECASE,
    )
    if not m:
        m = re.search(
            r"\b(?:кутия|чувал|дисплей|кашон)\s*(?:/|от|с)?\s*(\d+)\s*бр\b",
            text,
            flags=re.IGNORECASE,
        )
    if m:
        mult = int(m.group(1))
        if 2 <= mult <= 200 and qty <= 50:
            new_qty = round(qty * mult, 3)
            new_price = round(price_no_vat / mult, 6) if price_no_vat > 0 else 0.0
            return new_qty, new_price
    return qty, price_no_vat


def detect_currency(parsed):
    cur = str(parsed.get("currency", "")).upper().strip()
    evidence = normalize_text(parsed.get("currency_evidence", ""))
    if any(w in evidence for w in ["евро", "euro", "eur", "ц.", "цента"]):
        return "EUR"
    if cur in ("EUR", "BGN", "USD"):
        return cur
    return "EUR"


def prepare_image_part(uploaded_file, max_size=2200):
    raw_bytes = uploaded_file.getvalue()
    fname = uploaded_file.name.lower()
    if fname.endswith(".pdf"):
        return types.Part.from_bytes(data=raw_bytes, mime_type="application/pdf")
    img = Image.open(io.BytesIO(raw_bytes))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_size:
        ratio = max_size / float(max(w, h))
        img = img.resize((int(w * ratio), int(h * ratio)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")


def discover_available_models(client, preferred_model):
    fallback_order = ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.0-flash"]
    ordered = []
    if preferred_model:
        ordered.append(preferred_model)
    for m in fallback_order:
        if m not in ordered:
            ordered.append(m)

    try:
        available = set()
        for m in client.models.list():
            name = getattr(m, "name", "") or ""
            short = name.replace("models/", "")
            methods = getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or []
            if not methods or "generateContent" in methods:
                available.add(short)
        if available:
            filtered = [m for m in ordered if m in available]
            if filtered:
                return filtered
    except Exception:
        pass
    return ordered


def extract_invoice_with_gemini(client, part, preferred_model):
    prompt = """Ти си експерт счетоводител. Прочети внимателно прикачения документ (българска фактура или стокова разписка) и върни САМО валиден JSON обект без никакъв допълнителен текст или обяснения.

ПРАВИЛА ЗА ЧЕТЕНЕ НА ТАБЛИЦАТА:
1. Прочети всеки ред строго хоризонтално.
2. НИКОГА не прехвърляй количество, единична цена или стойност от долен или горен ред върху празни клетки. Ако на даден ред колоните за Ед. цена и Стойност са празни (бонус/промоция), запиши unit_price_no_vat: 0.0 и net_line_total: 0.0, като запазиш точното количество на този ред.
3. Препиши количеството и единичната цена без ДДС точно така, както са отпечатани на съответния ред (не умножавай и не дели по бройки в кашон/стек).
4. За валутата провери текста "Словом" и общите суми в долната част на документа (напр. "евро" -> EUR, "лева" -> BGN).
5. Прочети "Данъчна основа" (общата сума без ДДС от долната част на фактурата) в полето subtotal_no_vat.

Върни JSON точно в тази структура:
{
  "supplier_name": "Име на доставчика",
  "supplier_eik": "ЕИК без BG",
  "doc_number": "Номер на документа",
  "doc_date": "YYYY-MM-DD",
  "currency": "EUR",
  "currency_evidence": "Точен цитат от реда Словом или валутата долу",
  "subtotal_no_vat": 0.0,
  "vat_amount": 0.0,
  "total_with_vat": 0.0,
  "items": [
    {
      "raw_name": "Точно наименование на артикула от реда",
      "quantity": 0.0,
      "unit_price_no_vat": 0.0,
      "net_line_total": 0.0
    }
  ]
}"""

    models_to_try = discover_available_models(client, preferred_model)
    last_err = None

    for model_name in models_to_try:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[part, prompt],
                    config=types.GenerateContentConfig(
                        temperature=0.0,
                    ),
                )
                parsed = extract_json_block(response.text)
                return parsed, model_name, None
            except Exception as e:
                last_err = str(e)
                if "404" in last_err or "NOT_FOUND" in last_err or "INVALID_ARGUMENT" in last_err:
                    break
                time.sleep(1.5 * (attempt + 1))

    return None, None, last_err


def find_best_supplier(suppliers, supplier_eik, supplier_name):
    if not suppliers:
        return None
    clean_eik = re.sub(r"\D", "", str(supplier_eik or ""))
    if clean_eik:
        for s in suppliers:
            s_eik = re.sub(r"\D", "", str(s.get("ContragentTaxNum") or s.get("ContragentVatNum") or ""))
            if s_eik and (clean_eik == s_eik or clean_eik in s_eik or s_eik in clean_eik):
                return s
    norm_target = normalize_text(supplier_name)
    if norm_target:
        target_tokens = set(re.findall(r"[a-zа-я0-9]{3,}", norm_target)) - {"оод", "еоод", "еад", "ад", "ет", "сд"}
        best_s = None
        best_hits = 0
        for s in suppliers:
            s_norm = normalize_text(s.get("ContragentName", ""))
            s_tokens = set(re.findall(r"[a-zа-я0-9]{3,}", s_norm)) - {"оод", "еоод", "еад", "ад", "ет", "сд"}
            hits = len(target_tokens.intersection(s_tokens))
            if hits > best_hits:
                best_hits = hits
                best_s = s
        if best_s and best_hits > 0:
            return best_s
    return None


# ---------------- SIDEBAR ----------------
with st.sidebar:
    st.header("Настройки")
    default_api_key = get_secret("GEMINI_API_KEY", "")
    api_key = st.text_input("Google Gemini API Key", value=default_api_key, type="password")

    selected_model = st.selectbox(
        "AI модел за четене на фактури",
        options=["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.0-flash"],
        index=0,
    )

    st.divider()
    st.subheader("1. Номенклатура")
    nom_upload = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    nom_df = load_nomenclature_df(nom_upload)
    if not nom_df.empty:
        st.info(f"Използва се локален nomenklatura.xls ({len(nom_df)} артикула)")
    else:
        st.warning("Няма заредена номенклатура.")

    st.divider()
    st.subheader("2. Специални правила (Памет)")
    if "rules_text" not in st.session_state:
        st.session_state.rules_text = load_local_rules()
    rules_input = st.text_area(
        "Правила за съответствия и изключения:",
        value=st.session_state.rules_text,
        height=140,
    )
    if st.button("Запиши правилата локално"):
        st.session_state.rules_text = rules_input
        save_local_rules(rules_input)
        st.success("Правилата са запазени локално.")

    if st.button("Запази промените в GitHub"):
        st.session_state.rules_text = rules_input
        save_local_rules(rules_input)
        gh_token = get_secret("GITHUB_TOKEN", "")
        gh_repo = get_secret("GITHUB_REPO", "")
        ok, msg = push_rules_to_github(rules_input, gh_token, gh_repo)
        if ok:
            st.success(msg)
        else:
            st.error(msg)

    st.divider()
    st.subheader("3. Връзка с I-CASH (Чернова)")
    icash_url = st.text_input("I-CASH API URL", value=get_secret("ICASH_URL", "https://v1.icash.al/clientapi/v1"))
    icash_api_key = st.text_input("I-CASH API Key", value=get_secret("ICASH_API_KEY", ""), type="password")
    icash_secret_key = st.text_input("I-CASH Secret Key", value=get_secret("ICASH_SECRET_KEY", ""), type="password")
    icash_warehouse = st.text_input("Warehouse ID", value=str(get_secret("ICASH_WAREHOUSE_ID", "1")))
    icash_user_id = st.text_input("User ID", value=str(get_secret("ICASH_USER_ID", "2")))
    icash_store_id = st.text_input("Store ID", value=str(get_secret("ICASH_STORE_ID", "1")))
    icash_register_id = st.text_input("Cash Register ID", value=str(get_secret("ICASH_REGISTER_ID", "1")))


# ---------------- MAIN UI ----------------
st.title("Автоматичен импорт на фактури към I-CASH")

uploaded_files = st.file_uploader(
    "Качете снимки или PDF на фактури (може и няколко наведнъж)",
    type=["jpg", "jpeg", "png", "webp", "pdf"],
    accept_multiple_files=True,
)

if not uploaded_files:
    st.info("Качете една или повече снимки/PDF на фактура, за да започне разчитането.")
    st.stop()

if not api_key:
    st.error("Моля, въведете Google Gemini API Key в лявото меню или в Streamlit Secrets.")
    st.stop()

client = genai.Client(api_key=api_key.strip())

if "parsed_docs" not in st.session_state:
    st.session_state.parsed_docs = {}

for idx, up_file in enumerate(uploaded_files, start=1):
    file_key = f"{up_file.name}_{up_file.size}_{selected_model}"
    if file_key not in st.session_state.parsed_docs:
        with st.spinner(f"Разчитане на {up_file.name} с {selected_model}..."):
            part = prepare_image_part(up_file, max_size=2200)
            parsed, used_model, err = extract_invoice_with_gemini(client, part, selected_model)
            st.session_state.parsed_docs[file_key] = (parsed, used_model, err)

    parsed, used_model, err = st.session_state.parsed_docs[file_key]
    if err or not parsed:
        st.error(f"Временна грешка при връзка с Gemini API за {up_file.name}. Опитайте отново или сменете модела от лявото меню.")
        if err:
            st.caption(f"Детайли: {err}")
        continue

    doc_num = str(parsed.get("doc_number") or "").strip()
    supplier_name = str(parsed.get("supplier_name") or "").strip()
    supplier_eik = str(parsed.get("supplier_eik") or "").strip()
    currency = detect_currency(parsed)
    subtotal_no_vat = float(parsed.get("subtotal_no_vat") or 0.0)

    st.subheader(f"Документ {idx}/{len(uploaded_files)}: Фактура No {doc_num} ({up_file.name})")
    st.caption(f"Валута: {currency} | Модел: {used_model} | Разпознат доставчик: {supplier_name} | ЕИК: {supplier_eik}")

    raw_items = parsed.get("items") or []
    rows_state_key = f"df_rows_{file_key}"

    if rows_state_key not in st.session_state:
        table_rows = []
        for item in raw_items:
            raw_name = str(item.get("raw_name") or "").strip()
            qty = float(item.get("quantity") or 0.0)
            price_no_vat = float(item.get("unit_price_no_vat") or 0.0)

            qty, price_no_vat = apply_bulk_pack_conversion(raw_name, qty, price_no_vat)
            price_with_vat = round(price_no_vat * 1.20, 4) if price_no_vat > 0 else 0.0

            rule_hit = apply_manual_rules_to_line(raw_name, st.session_state.rules_text, nom_df)
            if rule_hit:
                art_no, matched_name = rule_hit
            else:
                art_no, matched_name = match_item_locally(raw_name, nom_df)

            table_rows.append({
                "Артикул": matched_name,
                "Kоличество": qty,
                "Доставна цена с ДДС": price_with_vat,
                "Доставна цена без ДДС": round(price_no_vat, 4),
                "Артикулен номер": art_no,
                "_Проверка (Фактура -> Номенклатура)": raw_name,
            })
        st.session_state[rows_state_key] = pd.DataFrame(table_rows)

    current_df = st.session_state[rows_state_key]

    # Бързо обучение
    if not current_df.empty and not nom_df.empty:
        with st.expander("Бързо обучение в номенклатурата и запомняне занапред", expanded=False):
            c1, c2, c3 = st.columns([3, 3, 1.5])
            with c1:
                row_options = [
                    f"Ред {i+1}: {r['_Проверка (Фактура -> Номенклатура)']}"
                    for i, r in current_df.iterrows()
                ]
                chosen_row_label = st.selectbox("1. Избери ред от фактурата", row_options, key=f"teach_row_{file_key}")
                chosen_idx = row_options.index(chosen_row_label)
            with c2:
                search_q = st.text_input("2. Търси по име или Арт No", key=f"teach_q_{file_key}")
                if search_q.strip():
                    sq = normalize_text(search_q)
                    matches = nom_df[
                        nom_df["norm_name"].str.contains(re.escape(sq), na=False)
                        | (nom_df["art_no"] == search_q.strip())
                    ].head(25)
                else:
                    cands = get_top_candidates(current_df.loc[chosen_idx, "_Проверка (Фактура -> Номенклатура)"], nom_df, 15)
                    matches = pd.DataFrame([{"art_no": a, "name": n} for a, n in cands])

                nom_choices = [f"{r['art_no']} - {r['name']}" for _, r in matches.iterrows()] if not matches.empty else []
                chosen_nom = st.selectbox("Съвпадение в номенклатурата", nom_choices, key=f"teach_nom_{file_key}")
            with c3:
                st.write("")
                st.write("")
                if st.button("Приложи и запомни", key=f"teach_btn_{file_key}") and chosen_nom:
                    sel_art, sel_name = chosen_nom.split(" - ", 1)
                    current_df.loc[chosen_idx, "Артикулен номер"] = sel_art.strip()
                    current_df.loc[chosen_idx, "Артикул"] = sel_name.strip()
                    st.session_state[rows_state_key] = current_df

                    raw_fact_name = current_df.loc[chosen_idx, "_Проверка (Фактура -> Номенклатура)"]
                    new_rule = f"{raw_fact_name} => {sel_art.strip()}"
                    cur_rules = st.session_state.rules_text.strip()
                    if new_rule not in cur_rules:
                        updated_rules = (cur_rules + "\n" + new_rule).strip()
                        st.session_state.rules_text = updated_rules
                        save_local_rules(updated_rules)
                    st.rerun()

    edited_df = st.data_editor(
        current_df,
        num_rows="dynamic",
        use_container_width=True,
        key=f"editor_{file_key}",
    )
    st.session_state[rows_state_key] = edited_df

    # Счетоводна проверка
    calc_net = float(
        (pd.to_numeric(edited_df["Kоличество"], errors="coerce").fillna(0)
         * pd.to_numeric(edited_df["Доставна цена без ДДС"], errors="coerce").fillna(0)).sum()
    )
    diff = round(calc_net - subtotal_no_vat, 2)
    if subtotal_no_vat > 0:
        if abs(diff) <= 0.05:
            st.success(f"Счетоводна проверка: Сборът без ДДС ({calc_net:.2f} {currency}) съвпада 100% с данъчната основа на фактурата ({subtotal_no_vat:.2f} {currency}).")
        else:
            st.error(f"Счетоводна проверка: Има разлика от {diff:+.2f} {currency}! Сбор от таблицата: {calc_net:.2f} {currency} | Данъчна основа по фактура: {subtotal_no_vat:.2f} {currency}")

    # Експорт в Excel
    export_cols = ["Артикул", "Kоличество", "Доставна цена с ДДС", "Доставна цена без ДДС", "Артикулен номер"]
    export_df = edited_df[[c for c in export_cols if c in edited_df.columns]].copy()
    excel_buf = io.BytesIO()
    with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
        export_df.to_excel(writer, index=False, sheet_name="Import")

    col_dl, col_icash = st.columns([1.5, 2])
    with col_dl:
        st.download_button(
            label=f"Изтегли Import_{doc_num or idx}.xlsx",
            data=excel_buf.getvalue(),
            file_name=f"Import_{doc_num or idx}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dl_{file_key}",
        )

    with col_icash:
        if st.button(f"Изпрати в I-CASH (Чернова) — Док. № {doc_num}", key=f"icash_btn_{file_key}"):
            if not (icash_api_key and icash_secret_key):
                st.error("Въведете I-CASH API Key и Secret Key в лявото меню.")
            else:
                with st.spinner("Изпращане към I-CASH..."):
                    ic_client = ICashClient(
                        base_url=icash_url,
                        api_key=icash_api_key,
                        secret_key=icash_secret_key,
                        warehouse_id=icash_warehouse,
                        user_id=icash_user_id,
                    )
                    ok_login, login_data = ic_client.login()
                    if not ok_login:
                        st.error(f"Грешка при вход в I-CASH: {login_data}")
                    else:
                        suppliers = ic_client.get_suppliers()
                        matched_sup = find_best_supplier(suppliers, supplier_eik, supplier_name)
                        contragent_id = matched_sup.get("ContragentID") if matched_sup else None
                        ok_op, op_res = ic_client.create_draft_delivery(
                            store_id=icash_store_id,
                            cash_register_id=icash_register_id,
                            contragent_id=contragent_id,
                            doc_number=doc_num,
                            rows=edited_df.to_dict(orient="records"),
                        )
                        if ok_op:
                            sup_label = matched_sup.get("ContragentName") if matched_sup else "Неразпознат"
                            st.success(
                                f"Създадена е чернова в I-CASH (Операция № {op_res['OperationID']})! "
                                f"Доставчик: {sup_label} | Добавени редове: {op_res['added_count']}"
                            )
                            if op_res.get("skipped"):
                                st.warning("Пропуснати редове: " + ", ".join(op_res["skipped"]))
                        else:
                            st.error(str(op_res))

    st.divider()
