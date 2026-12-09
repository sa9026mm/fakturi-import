import io
import json
import os
import re
import time
import base64
import pandas as pd
import requests
import streamlit as st
from PIL import Image
from google import genai
from google.genai import types

try:
    from icash_api import ICashClient
except Exception:
    ICashClient = None

st.set_page_config(
    page_title="Автоматичен импорт на фактури към I-CASH",
    layout="wide",
    initial_sidebar_state="expanded",
)

RULES_FILE = "rules.txt"
LEARNED_FILE = "learned_mappings.json"
NOMENCLATURE_LOCAL = "nomenklatura.xls"


def load_text_file(path, default=""):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            pass
    return default


def save_text_file(path, content):
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def load_json_file(path, default=None):
    if default is None:
        default = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


def save_json_file(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def push_file_to_github(file_path, content_str, commit_msg):
    token = st.secrets.get("GITHUB_TOKEN", "")
    repo = st.secrets.get("GITHUB_REPO", "")
    branch = st.secrets.get("GITHUB_BRANCH", "main")
    if not token or not repo:
        return False, "Липсват GITHUB_TOKEN или GITHUB_REPO в Streamlit Secrets."
    url = f"https://api.github.com/repos/{repo}/contents/{file_path}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    sha = None
    r_get = requests.get(url, headers=headers, params={"ref": branch}, timeout=15)
    if r_get.status_code == 200:
        sha = r_get.json().get("sha")

    payload = {
        "message": commit_msg,
        "content": base64.b64encode(content_str.encode("utf-8")).decode("utf-8"),
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha

    r_put = requests.put(url, headers=headers, json=payload, timeout=15)
    if r_put.status_code in (200, 201):
        return True, "Успешно запазено в GitHub!"
    return False, f"GitHub грешка ({r_put.status_code}): {r_put.text}"


def normalize_text(s):
    if s is None:
        return ""
    s = str(s).lower().strip()
    s = re.sub(r"[^a-zа-я0-9.,/\s-]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def strip_pack_markers(name):
    s = str(name or "")
    s = re.sub(r"/\s*[xхXХ]\s*\d+\s*/?", " ", s)
    s = re.sub(r"/\s*\d+\s*бр\.?\s*(кутия|чувал|стек|кашон|дисплей|пакет)?", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def load_nomenclature(uploaded_file=None):
    df = None
    source_name = ""
    if uploaded_file is not None:
        source_name = uploaded_file.name
        raw = uploaded_file.read()
        uploaded_file.seek(0)
        if source_name.lower().endswith(".csv"):
            for enc in ("utf-8", "cp1251", "latin1"):
                try:
                    df = pd.read_csv(io.BytesIO(raw), encoding=enc, sep=None, engine="python")
                    break
                except Exception:
                    continue
        else:
            for engine in (None, "openpyxl", "xlrd"):
                try:
                    df = pd.read_excel(io.BytesIO(raw), engine=engine)
                    break
                except Exception:
                    continue
    elif os.path.exists(NOMENCLATURE_LOCAL):
        source_name = NOMENCLATURE_LOCAL
        for engine in (None, "openpyxl", "xlrd"):
            try:
                df = pd.read_excel(NOMENCLATURE_LOCAL, engine=engine)
                break
            except Exception:
                continue

    if df is None or df.empty:
        return pd.DataFrame(columns=["art_no", "name", "norm_name", "tokens"]), ""

    cols = list(df.columns)
    art_col = None
    name_col = None
    for c in cols:
        cl = str(c).lower()
        if art_col is None and any(k in cl for k in ("артикул", "код", "номер", "id", "inv", "no", "№")):
            if "име" not in cl and "наименование" not in cl and "name" not in cl:
                art_col = c
        if name_col is None and any(k in cl for k in ("наименование", "артикул", "име", "стока", "name", "item")):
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
        art_str = ""
        if not pd.isna(raw_art):
            try:
                art_str = str(int(float(str(raw_art).strip())))
            except Exception:
                art_str = str(raw_art).strip()
        name_str = str(raw_name).strip()
        norm = normalize_text(name_str)
        tokens = set(re.findall(r"[a-zа-я0-9]{2,}", norm))
        records.append({
            "art_no": art_str,
            "name": name_str,
            "norm_name": norm,
            "tokens": tokens,
        })

    return pd.DataFrame(records), source_name


def find_top_candidates(query_name, nom_df, top_k=15):
    if nom_df.empty:
        return []
    cleaned = strip_pack_markers(query_name)
    q_norm = normalize_text(cleaned)
    q_tokens = set(re.findall(r"[a-zа-я0-9]{2,}", q_norm))
    if not q_tokens:
        return []

    scored = []
    for _, row in nom_df.iterrows():
        t_set = row["tokens"]
        if not t_set:
            continue
        overlap = len(q_tokens & t_set)
        if overlap == 0:
            continue
        score = overlap / max(len(q_tokens), 1) + 0.3 * (overlap / max(len(t_set), 1))
        if q_norm in row["norm_name"] or row["norm_name"] in q_norm:
            score += 0.5
        scored.append((score, row["art_no"], row["name"]))

    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[:top_k]


def prepare_image_part(uploaded_file, max_size=2200):
    raw_bytes = uploaded_file.read()
    uploaded_file.seek(0)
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


def extract_json_block(text):
    if not text:
        return {}
    cleaned = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL)
    if m:
        cleaned = m.group(1)
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def discover_candidate_models(client, preferred_model):
    # Актуални активни модели в Google AI Studio (без спрените 2.5-pro / 2.5-flash)
    fallback_order = [
        "gemini-3.1-pro-preview",
        "gemini-3.1-flash-lite-preview",
        "gemini-2.5-flash-lite",
        "gemini-3-flash",
        "gemini-2.0-flash",
    ]
    discovered = []
    try:
        for m in client.models.list():
            m_name = getattr(m, "name", "") or ""
            short_name = m_name.replace("models/", "")
            actions = getattr(m, "supported_actions", []) or []
            if actions and "generateContent" not in actions:
                continue
            low = short_name.lower()
            if any(skip in low for skip in ("embedding", "imagen", "veo", "tts", "audio", "aqa", "robotics")):
                continue
            if "gemini" in low:
                discovered.append(short_name)
    except Exception:
        discovered = []

    ordered = []
    if preferred_model:
        ordered.append(preferred_model)

    if discovered:
        # Подреждаме откритите реално налични модели по приоритет
        priority_patterns = [
            "gemini-3.1-pro",
            "gemini-3-pro",
            "gemini-3.1-flash-lite",
            "gemini-3-flash",
            "gemini-2.5-flash-lite",
            "gemini-2.0-flash",
        ]
        for pat in priority_patterns:
            for d in discovered:
                if pat in d and d not in ordered:
                    ordered.append(d)
        for d in discovered:
            if d not in ordered:
                ordered.append(d)
    else:
        for f in fallback_order:
            if f not in ordered:
                ordered.append(f)

    return ordered


def extract_invoice_with_gemini(client, file_part, preferred_model):
    prompt = """Ти си експерт счетоводител и OCR система за български стокови фактури.
Прочети внимателно таблицата с артикули от документа и върни САМО валиден JSON обект без никакъв допълнителен текст.

КРИТИЧНИ ПРАВИЛА ЗА ЧЕТЕНЕ НА ТАБЛИЦАТА:
1. Чети всеки ред СТРОГО ХОРИЗОНТАЛНО. НИКОГА не прехвърляй цена или количество от долен/горен ред върху съседен ред!
2. Ако на даден ред (например промоция или бонус) клетките за единична цена и стойност са празни или 0, запиши unit_price_no_vat: 0.0 и net_line_total: 0.0, като запазиш точното количество на този ред.
3. Запиши буквално количеството и единичната цена без ДДС, както са отпечатани на фактурата (не ги умножавай сам).
4. Определи валутата (EUR или BGN) по означенията в таблицата и реда "Словом" (ако пише "евро" или "ц.", валутата е "EUR").
5. Извлечи "Данъчна основа" (общата сума без ДДС от долната част на фактурата) в полето subtotal_no_vat.

Върни JSON точно в този формат:
{
  "supplier_name": "",
  "supplier_eik": "",
  "doc_number": "",
  "doc_date": "",
  "currency": "EUR",
  "currency_evidence": "",
  "subtotal_no_vat": 0.0,
  "items": [
    {
      "raw_name": "",
      "quantity": 0.0,
      "unit_price_no_vat": 0.0,
      "net_line_total": 0.0
    }
  ]
}"""

    models_to_try = discover_candidate_models(client, preferred_model)
    last_err = ""

    for model_name in models_to_try[:6]:
        for attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=[file_part, prompt],
                    config=types.GenerateContentConfig(temperature=0.0),
                )
                parsed = extract_json_block(resp.text or "")
                if parsed and isinstance(parsed, dict) and "items" in parsed:
                    return parsed, model_name, ""
                last_err = f"Модел {model_name} върна празен или невалиден JSON."
                break
            except Exception as e:
                err_str = str(e)
                last_err = f"[{model_name}] {err_str}"
                # При 404 (спрян модел) или 400 веднага минаваме на следващия модел без чакане
                if "404" in err_str or "NOT_FOUND" in err_str or "400" in err_str:
                    break
                if ("503" in err_str or "429" in err_str or "UNAVAILABLE" in err_str) and attempt == 0:
                    time.sleep(2)
                    continue
                break

    return None, "", last_err


def apply_bulk_pack_conversion(raw_name, qty, unit_price_no_vat, net_line_total):
    """
    Превръща групови търговски опаковки (КУТИЯ, ЧУВАЛ, ДИСПЛЕЙ, КАШОН) в единични бройки
    САМО когато в текста изрично има '/ N БР. КУТИЯ' или '/ N БР. ЧУВАЛ' и фактурата е таксувала
    цялата опаковка (напр. 2 кутии чай по 25 бр. = 50 бр., 1 чувал Зайо Байо по 20 бр. = 20 бр.).
    Не пипа редове с '/Х 12/' или '/Х 24/' при бири/водки/солети, които вече са на единична бройка.
    """
    text = str(raw_name or "")
    m = re.search(
        r"/\s*(\d+)\s*бр\.?\s*(кутия|чувал|дисплей|кашон|пакет)",
        text,
        flags=re.IGNORECASE,
    )
    if not m:
        return qty, unit_price_no_vat

    pack_size = int(m.group(1))
    if pack_size <= 1 or qty <= 0 or unit_price_no_vat <= 0:
        return qty, unit_price_no_vat

    # Проверка дали цената на единица след делене остава реалистична (>= 0.03 EUR/BGN)
    single_price = unit_price_no_vat / float(pack_size)
    if single_price < 0.03:
        return qty, unit_price_no_vat

    new_qty = round(qty * pack_size, 4)
    new_price = round(single_price, 6)
    return new_qty, new_price


def detect_currency(parsed):
    ev = f"{parsed.get('currency', '')} {parsed.get('currency_evidence', '')}".lower()
    if any(k in ev for k in ("eur", "евро", "euro", "€", "ц.")):
        return "EUR"
    return "BGN"


def match_items_with_nomenclature(items, nom_df, learned_map, rules_text):
    rows = []
    for it in items:
        raw_name = str(it.get("raw_name", "")).strip()
        qty = float(it.get("quantity", 0) or 0)
        price_no_vat = float(it.get("unit_price_no_vat", 0) or 0)
        net_total = float(it.get("net_line_total", 0) or 0)

        if price_no_vat == 0 and net_total > 0 and qty > 0:
            price_no_vat = round(net_total / qty, 6)

        qty, price_no_vat = apply_bulk_pack_conversion(raw_name, qty, price_no_vat, net_total)
        price_with_vat = round(price_no_vat * 1.20, 4) if price_no_vat > 0 else 0.0

        art_no = ""
        art_name = ""

        # 1. Проверка в запаметените връзки от Бързо обучение
        norm_raw = normalize_text(raw_name)
        if raw_name in learned_map:
            art_no = str(learned_map[raw_name].get("art_no", ""))
            art_name = str(learned_map[raw_name].get("name", ""))
        elif norm_raw in learned_map:
            art_no = str(learned_map[norm_raw].get("art_no", ""))
            art_name = str(learned_map[norm_raw].get("name", ""))

        # 2. Проверка на специални правила от паметта (напр. Шато Карнобат 3л -> Арт 10)
        if not art_no and rules_text and not nom_df.empty:
            for line in rules_text.splitlines():
                m_rule = re.search(r"арт\.?\s*№?\s*(\d+)", line, flags=re.IGNORECASE)
                if m_rule:
                    target_art = m_rule.group(1)
                    rule_words = [
                        w for w in re.findall(r"[a-zа-я0-9]{3,}", normalize_text(line))
                        if w not in ("всички", "разфасовки", "влизат", "под", "арт", "сортове")
                    ]
                    if rule_words and all(w in norm_raw for w in rule_words[:2]):
                        sub = nom_df[nom_df["art_no"] == target_art]
                        if not sub.empty:
                            art_no = target_art
                            art_name = sub.iloc[0]["name"]
                            break

        # 3. Локално търсене в номенклатурата
        if not art_no and not nom_df.empty:
            cands = find_top_candidates(raw_name, nom_df, top_k=5)
            if cands:
                art_no = cands[0][1]
                art_name = cands[0][2]

        rows.append({
            "Артикул": art_name,
            "Kоличество": qty,
            "Доставна цена с ДДС": price_with_vat,
            "Доставна цена без ДДС": round(price_no_vat, 4),
            "Артикулен номер": art_no,
            "_Проверка (Фактура -> Номенклатура)": raw_name,
        })

    return pd.DataFrame(rows)


# --- SIDEBAR ---
with st.sidebar:
    st.header("Настройки")
    secret_key = st.secrets.get("GEMINI_API_KEY", "")
    api_key = st.text_input("Google Gemini API Key", value=secret_key, type="password")

    model_options = [
        "gemini-3.1-pro-preview",
        "gemini-3.1-flash-lite-preview",
        "gemini-2.5-flash-lite",
        "gemini-3-flash",
    ]
    selected_model = st.selectbox("AI модел за четене на фактури", model_options, index=0)

    st.divider()
    st.subheader("1. Номенклатура")
    nom_file = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    nom_df, nom_source = load_nomenclature(nom_file)
    if not nom_df.empty:
        st.info(f"Използва се локален {nom_source} ({len(nom_df)} артикула)")
    else:
        st.warning("Няма заредена номенклатура.")

    st.divider()
    st.subheader("2. Специални правила (Памет)")
    current_rules = load_text_file(RULES_FILE, "")
    rules_input = st.text_area("Правила за съответствия и изключения:", value=current_rules, height=130)
    if st.button("Запиши правилата локално"):
        save_text_file(RULES_FILE, rules_input)
        st.success("Правилата са записани локално!")

    if st.button("Запази промените в GitHub"):
        save_text_file(RULES_FILE, rules_input)
        ok, msg = push_file_to_github(RULES_FILE, rules_input, "Update rules.txt from FakturiApp")
        if ok:
            st.success(msg)
        else:
            st.error(msg)

    st.divider()
    st.subheader("3. Връзка с I-CASH (Чернова)")
    icash_url = st.secrets.get("ICASH_URL", "https://v4.icash.bg/clientapi/v1")
    icash_api_key = st.secrets.get("ICASH_API_KEY", "")
    icash_secret = st.secrets.get("ICASH_SECRET_KEY", "")
    icash_wh = st.secrets.get("ICASH_WAREHOUSE_ID", "")
    icash_user = st.secrets.get("ICASH_USER_ID", "2")
    icash_store = st.secrets.get("ICASH_STORE_ID", "1")
    icash_reg = st.secrets.get("ICASH_CASH_REGISTER_ID", "1")
    st.caption(f"Склад ID: {icash_wh or 'не е зададен'} | Обект ID: {icash_store}")


# --- MAIN PAGE ---
st.title("Автоматичен импорт на фактури към I-CASH")

uploaded_docs = st.file_uploader(
    "Качете снимки или PDF на фактури (може и няколко наведнъж)",
    type=["jpg", "jpeg", "png", "pdf"],
    accept_multiple_files=True,
)

if not api_key:
    st.warning("Моля, въведете Google Gemini API Key в лявото меню или в Streamlit Secrets.")
    st.stop()

client = genai.Client(api_key=api_key)
learned_map = load_json_file(LEARNED_FILE, {})

if uploaded_docs:
    for idx, up_file in enumerate(uploaded_docs, start=1):
        file_key = f"parsed_{up_file.name}_{up_file.size}"
        if file_key not in st.session_state:
            with st.spinner(f"Разчитане на {up_file.name} с {selected_model}..."):
                part = prepare_image_part(up_file, max_size=2200)
                parsed, used_model, err_msg = extract_invoice_with_gemini(client, part, selected_model)
                if parsed is None:
                    st.error(f"Грешка при връзка с Gemini API за {up_file.name}. Опитайте отново или сменете модела от лявото меню.")
                    if err_msg:
                        st.caption(f"Детайли: {err_msg}")
                    continue
                st.session_state[file_key] = (parsed, used_model)

        parsed, used_model = st.session_state[file_key]
        doc_no = str(parsed.get("doc_number", "")).strip()
        supplier_name = str(parsed.get("supplier_name", "")).strip()
        supplier_eik = str(parsed.get("supplier_eik", "")).strip()
        currency = detect_currency(parsed)
        subtotal_inv = float(parsed.get("subtotal_no_vat", 0) or 0)

        st.subheader(f"Документ {idx}/{len(uploaded_docs)}: Фактура No {doc_no} ({up_file.name})")
        st.caption(
            f"Валута: {currency} | Модел: {used_model} | Разпознат доставчик: {supplier_name} | ЕИК: {supplier_eik}"
        )

        df_key = f"df_{up_file.name}_{up_file.size}"
        if df_key not in st.session_state:
            st.session_state[df_key] = match_items_with_nomenclature(
                parsed.get("items", []), nom_df, learned_map, rules_input
            )

        df_current = st.session_state[df_key]

        # Бързо търсене в номенклатурата и запаметяване занапред
        if not df_current.empty:
            with st.expander("Бързо търсене в номенклатурата и запаметяване занапред:", expanded=True):
                c1, c2, c3 = st.columns([3, 3, 1.5])
                row_options = [
                    f"Ред {i+1}: {r['_Проверка (Фактура -> Номенклатура)']}"
                    for i, r in df_current.iterrows()
                ]
                chosen_row_label = c1.selectbox("1. Избери ред от фактурата", row_options, key=f"sel_row_{idx}")
                chosen_row_idx = int(chosen_row_label.split(":")[0].replace("Ред", "").strip()) - 1

                search_q = c2.text_input("2. Търси по име или Арт No", key=f"search_nom_{idx}")
                filtered_nom = nom_df
                if search_q.strip() and not nom_df.empty:
                    sq = normalize_text(search_q)
                    filtered_nom = nom_df[
                        nom_df["norm_name"].str.contains(re.escape(sq), na=False)
                        | nom_df["art_no"].str.contains(re.escape(search_q.strip()), na=False)
                    ]
                nom_choices = [
                    f"{r['art_no']} - {r['name']}" for _, r in filtered_nom.head(50).iterrows()
                ]
                selected_nom_choice = c2.selectbox(
                    "Резултати от номенклатурата", nom_choices, key=f"nom_res_{idx}"
                ) if nom_choices else ""

                if c3.button("Приложи и запомни", key=f"apply_learn_{idx}") and selected_nom_choice:
                    parts = selected_nom_choice.split(" - ", 1)
                    new_art_no = parts[0].strip()
                    new_art_name = parts[1].strip() if len(parts) > 1 else ""
                    raw_inv_name = df_current.at[chosen_row_idx, "_Проверка (Фактура -> Номенклатура)"]

                    df_current.at[chosen_row_idx, "Артикулен номер"] = new_art_no
                    df_current.at[chosen_row_idx, "Артикул"] = new_art_name
                    st.session_state[df_key] = df_current

                    learned_map[raw_inv_name] = {"art_no": new_art_no, "name": new_art_name}
                    save_json_file(LEARNED_FILE, learned_map)
                    st.rerun()

        edited_df = st.data_editor(
            df_current,
            num_rows="dynamic",
            use_container_width=True,
            key=f"editor_{idx}",
        )
        st.session_state[df_key] = edited_df

        # Счетоводна проверка на сбора без ДДС спрямо данъчната основа на фактурата
        calc_subtotal = round(
            float((edited_df["Kоличество"].fillna(0) * edited_df["Доставна цена без ДДС"].fillna(0)).sum()),
            2,
        )
        if subtotal_inv > 0:
            diff = round(calc_subtotal - subtotal_inv, 2)
            if abs(diff) <= 0.03:
                st.success(
                    f"Счетоводна проверка: Сборът без ДДС ({calc_subtotal:.2f} {currency}) съвпада 100% с данъчната основа на фактурата ({subtotal_inv:.2f} {currency})."
                )
            else:
                st.error(
                    f"Счетоводна проверка: Има разлика от {diff:+.2f} {currency}! Сбор от таблицата: {calc_subtotal:.2f} {currency} | Данъчна основа по фактура: {subtotal_inv:.2f} {currency}"
                )

        col_exp, col_icash = st.columns([1, 1])

        # Изтегляне на Excel
        out_buf = io.BytesIO()
        export_cols = ["Артикул", "Kоличество", "Доставна цена с ДДС", "Доставна цена без ДДС", "Артикулен номер"]
        edited_df[export_cols].to_excel(out_buf, index=False)
        col_exp.download_button(
            label=f"Изтегли Import_{doc_no or idx}.xlsx",
            data=out_buf.getvalue(),
            file_name=f"Import_{doc_no or idx}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dl_{idx}",
        )

        # Запис като чернова в I-CASH
        if ICashClient is not None and icash_api_key and icash_secret and icash_wh:
            if col_icash.button(f"Изпрати като чернова в I-CASH (Фактура {doc_no})", key=f"icash_btn_{idx}"):
                with st.spinner("Свързване с I-CASH и запис на чернова..."):
                    ic = ICashClient(icash_url, icash_api_key, icash_secret, icash_wh, icash_user)
                    ok_login, login_data = ic.login()
                    if not ok_login:
                        st.error(f"Грешка при вход в I-CASH: {login_data}")
                    else:
                        suppliers = ic.get_suppliers()
                        contragent_id = None
                        clean_eik = re.sub(r"\D", "", supplier_eik)
                        for s in suppliers:
                            s_eik = re.sub(r"\D", "", str(s.get("ContragentTaxNum", "") or s.get("ContragentVatNum", "")))
                            if clean_eik and s_eik and clean_eik in s_eik:
                                contragent_id = s.get("ContragentID")
                                break
                        if not contragent_id and supplier_name:
                            sn = normalize_text(supplier_name)
                            for s in suppliers:
                                if sn and sn in normalize_text(s.get("ContragentName", "")):
                                    contragent_id = s.get("ContragentID")
                                    break

                        ok_op, op_res = ic.create_draft_delivery(
                            store_id=icash_store,
                            cash_register_id=icash_reg,
                            contragent_id=contragent_id,
                            doc_number=doc_no,
                            rows=edited_df.to_dict(orient="records"),
                        )
                        if ok_op:
                            st.success(
                                f"Успешно създадена чернова в I-CASH (Операция № {op_res['OperationID']}) с {op_res['added_count']} артикула!"
                            )
                            if op_res.get("skipped"):
                                st.warning("Пропуснати редове: " + ", ".join(op_res["skipped"]))
                        else:
                            st.error(str(op_res))
