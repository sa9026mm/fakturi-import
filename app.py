import streamlit as st
import pandas as pd
import io
import json
import os
import re

st.set_page_config(page_title="Импорт на фактури към I-CASH", layout="wide")

RULES_FILE = "special_rules.json"
LEARNED_FILE = "learned_mappings.json"

def load_json(filepath, default):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default

def save_json(filepath, data):
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def normalize_code(value):
    """Keep spreadsheet product codes stable when Excel stores them as numbers."""
    if pd.isna(value):
        return ""
    text = str(value).strip()
    return re.sub(r"\.0+$", "", text)

def parse_local_number(value):
    """Parse decimal values in both 1,23 and 1.234,56 formats."""
    if pd.isna(value):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("\u00a0", "").replace(" ", "")
    if not text:
        return 0.0
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return 0.0

def rule_match(invoice_name, nom_df, rules_text):
    """Apply simple, explicit special rules such as 'Шато Карнобат -> Арт № 10'."""
    invoice_norm = normalize_text(invoice_name)
    for line in str(rules_text or "").splitlines():
        line = line.strip().lstrip("-*• ")
        if not line:
            continue
        target_match = re.search(r"арт(?:икулен)?\s*(?:№|номер)\s*(празен|[^\s.]+)", line, re.I)
        if not target_match:
            continue
        target = target_match.group(1).strip()
        # Text before the action describes the item or condition the rule applies to.
        condition = re.split(r"\s*(?:\b(?:влизат|влиза|липсва|оставям)\b|->)", line, maxsplit=1, flags=re.I)[0]
        condition = re.sub(r"^всички\s+(?:разфасовки|сортове|видове|артикули)\s*", "", condition, flags=re.I)
        condition = re.sub(r"^всички\s+", "", condition, flags=re.I)
        condition = normalize_text(condition)
        tokens = [token for token in condition.split() if len(token) > 1 and token not in {"на", "за", "в", "от"}]
        if not tokens or not all(token in invoice_norm for token in tokens):
            continue
        if target.lower() == "празен":
            return "", ""
        target_code = normalize_code(target)
        matches = nom_df[nom_df["Артикулен номер"].map(normalize_code) == target_code]
        if not matches.empty:
            return str(matches.iloc[0]["Артикул"]).strip(), target_code
    return None

if "special_rules" not in st.session_state:
    st.session_state.special_rules = load_json(
        RULES_FILE,
        "- Всички разфасовки 3л на Шато Карнобат влизат под Арт № 10.\n"
        "- Всички сортове Вино Сайкъл 750мл влизат под Арт № 18.\n"
        "- Трапезна вода Сердика липсва в номенклатурата -> оставям Арт № празен."
    )

if "learned_mappings" not in st.session_state:
    st.session_state.learned_mappings = load_json(LEARNED_FILE, {})

def normalize_text(text):
    if pd.isna(text):
        return ""
    text = str(text).lower().strip()
    # Премахване на маркировки за стек/кашон (/Х 6/, /X12/, и др.) при сравнение
    text = re.sub(r'/\s*[хx]\s*\d+\s*/?', ' ', text)
    text = re.sub(r'[^а-яa-z0-9\s\.\,]', ' ', text)
    return " ".join(text.split())

def extract_pack_multiplier(text):
    """Извлича бройката в стек/кашон (напр. от /Х 6/ -> 6), ако е нужно."""
    if pd.isna(text):
        return 1
    match = re.search(r'/\s*[хx]\s*(\d+)\s*/?', str(text), flags=re.IGNORECASE)
    if match:
        val = int(match.group(1))
        return val if val > 0 else 1
    return 1

def match_nomenclature(invoice_name, nom_df, learned_dict):
    clean_inv = str(invoice_name).strip()
    if not clean_inv:
        return "", ""

    # 1. Проверка в запаметените връзки (Бързо обучение)
    if clean_inv in learned_dict:
        entry = learned_dict[clean_inv]
        return entry.get("name", ""), normalize_code(entry.get("code", ""))

    if nom_df is None or nom_df.empty:
        return "", ""

    inv_norm = normalize_text(clean_inv)
    inv_tokens = set(inv_norm.split())
    if not inv_tokens:
        return "", ""

    best_score = 0.0
    best_name = ""
    best_code = ""

    for _, row in nom_df.iterrows():
        nom_name = str(row["Артикул"]).strip()
        nom_code = str(row["Артикулен номер"]).strip()
        nom_norm = normalize_text(nom_name)
        nom_tokens = set(nom_norm.split())
        if not nom_tokens:
            continue

        # A conflicting explicit size/volume is a disqualifier (e.g. 500 ml vs 700 ml).
        invoice_numbers = set(re.findall(r"\b[\w]*\d+[\w]*\b", inv_norm))
        nomen_numbers = set(re.findall(r"\b[\w]*\d+[\w]*\b", nom_norm))
        if invoice_numbers and nomen_numbers and not invoice_numbers.intersection(nomen_numbers):
            continue

        common = inv_tokens.intersection(nom_tokens)
        score = len(common) / max(len(inv_tokens), len(nom_tokens))
        if score > best_score:
            best_score = score
            best_name = nom_name
            best_code = nom_code

    # Праг на съвпадение, за да не остават празни при близко име
    if best_score >= 0.55:
        return best_name, best_code

    return "", ""

def parse_nomenclature_file(uploaded_file):
    name = uploaded_file.name.lower()
    if name.endswith(".csv"):
        df = pd.read_csv(uploaded_file)
    else:
        df = pd.read_excel(uploaded_file)

    cols = list(df.columns)
    code_col = cols[0]
    name_col = cols[1] if len(cols) > 1 else cols[0]

    for c in cols:
        cl = str(c).lower()
        if any(k in cl for k in ["код", "номер", "№", "code", "id"]):
            code_col = c
        if any(k in cl for k in ["име", "наименование", "артикул", "name", "стока"]):
            name_col = c

    out = pd.DataFrame({
        "Артикулен номер": df[code_col].map(normalize_code),
        "Артикул": df[name_col].fillna("").astype(str).str.strip()
    })
    out = out[out["Артикул"] != ""].reset_index(drop=True)
    return out

# --- СТРАНИЧНО МЕНЮ (НАСТРОЙКИ) ---
with st.sidebar:
    st.header("⚙️ Настройки")

    st.subheader("1. Номенклатура")
    nom_file = st.file_uploader(
        "Качи нов XLS/XLSX/CSV (по желание)",
        type=["xls", "xlsx", "csv"]
    )
    if nom_file is not None:
        try:
            st.session_state.nom_df = parse_nomenclature_file(nom_file)
        except Exception as e:
            st.error(f"Грешка при четене на номенклатурата: {e}")

    if "nom_df" in st.session_state and st.session_state.nom_df is not None:
        st.success(f"Заредени {len(st.session_state.nom_df)} артикула от номенклатурата.")
    else:
        st.session_state.nom_df = pd.DataFrame(columns=["Артикулен номер", "Артикул"])
        st.info("Качи файл с номенклатура, за да се попълват автоматично артикулите.")

    st.divider()

    st.subheader("2. Специални правила")
    rules_text = st.text_area(
        "Правила за разпознаване:",
        value=st.session_state.special_rules,
        height=160
    )
    if st.button("💾 Запази правилата"):
        st.session_state.special_rules = rules_text
        save_json(RULES_FILE, rules_text)
        st.success("Правилата са записани във файловата система на текущата инстанция. При рестарт или ново разполагане може да се наложи да ги въведеш отново.")

    st.divider()

    st.subheader("3. Връзка с I-CASH")
    if st.button("🔗 Свържи се с I-CASH"):
        st.info("Директната връзка с I-CASH още не е конфигурирана в тази версия. Засега можеш да изтеглиш Excel файла за импорт.")

# --- ОСНОВЕН ЕКРАН ---
with st.expander("⚡ Бързо обучение: запомни връзка между артикулите"):
    col_q1, col_q2, col_q3, col_q4 = st.columns([3, 3, 2, 1])
    with col_q1:
        raw_inv_name = st.text_input("Текст от фактурата (_Проверка)")
    with col_q2:
        target_art_name = st.text_input("Точно име на Артикул")
    with col_q3:
        target_art_code = st.text_input("Артикулен номер")
    with col_q4:
        st.write("")
        st.write("")
        if st.button("Запази"):
            if raw_inv_name.strip():
                st.session_state.learned_mappings[raw_inv_name.strip()] = {
                    "name": target_art_name.strip(),
                    "code": target_art_code.strip()
                }
                save_json(LEARNED_FILE, st.session_state.learned_mappings)
                st.success("Връзката е записана във файловата система на текущата инстанция. При рестарт или ново разполагане може да се наложи да я въведеш отново.")

st.subheader("📄 Обработка на фактура")
col_up, col_mode = st.columns([2, 1])
with col_up:
    invoice_file = st.file_uploader(
        "Качи файл с фактура (XLS, XLSX, CSV)",
        type=["xls", "xlsx", "csv"],
        key="invoice_uploader"
    )
with col_mode:
    qty_mode = st.radio(
        "Мерна единица на количеството във фактурата:",
        options=[
            "Бройки (не умножавай по /Х N/)",
            "Стекове/Кашони (умножи по /Х N/)"
        ],
        index=0,
        help="По подразбиране взима точното количество от фактурата без да го умножава повторно по /Х 6/."
    )

def process_invoice_df(raw_df, nom_df, learned_dict, multiply_packs=False):
    # Откриване на колоните във входната фактура
    name_col = None
    qty_col = None
    price_col = None

    for c in raw_df.columns:
        cl = str(c).lower()
        if name_col is None and any(k in cl for k in ["артикул", "стока", "наименование", "описание", "name", "проверка"]):
            name_col = c
        elif qty_col is None and any(k in cl for k in ["количество", "кол", "qty", "брой"]):
            qty_col = c
        elif price_col is None and any(k in cl for k in ["цена", "ед. цена", "доставна", "price"]):
            price_col = c

    if name_col is None:
        name_col = raw_df.columns[0]
    if qty_col is None and len(raw_df.columns) > 1:
        qty_col = raw_df.columns[1]
    if price_col is None and len(raw_df.columns) > 2:
        price_col = raw_df.columns[2]

    rows = []
    for idx, r in raw_df.iterrows():
        check_name = str(r.get(name_col, "")).strip()
        if not check_name or check_name.lower() == "nan":
            continue

        raw_qty = parse_local_number(r.get(qty_col, 0))
        raw_price = parse_local_number(r.get(price_col, 0))

        # Корекция на бъга с двойно умножение/деление по /Х 6/, /Х 12/, /Х 50/
        if multiply_packs:
            mult = extract_pack_multiplier(check_name)
            final_qty = raw_qty * mult
            final_price = (raw_price / mult) if mult > 0 else raw_price
        else:
            final_qty = raw_qty
            final_price = raw_price

        special_match = rule_match(check_name, nom_df, st.session_state.get("special_rules", ""))
        if special_match is None:
            matched_name, matched_code = match_nomenclature(check_name, nom_df, learned_dict)
        else:
            matched_name, matched_code = special_match

        # Ако няма съвпадение в номенклатурата, попълваме изчистеното име от фактурата, за да не стои празно
        if not matched_name:
            matched_name = check_name

        rows.append({
            "№": len(rows) + 1,
            "Артикул": matched_name,
            "Артикулен номер": matched_code,
            "Количество": round(final_qty, 3),
            "Доставна цена без ДДС": round(final_price, 4),
            "_Проверка": check_name
        })

    return pd.DataFrame(rows)

if invoice_file is not None:
    try:
        if invoice_file.name.lower().endswith(".csv"):
            raw_inv_df = pd.read_csv(invoice_file)
        else:
            raw_inv_df = pd.read_excel(invoice_file)

        multiply_flag = qty_mode.startswith("Стекове")
        result_df = process_invoice_df(
            raw_inv_df,
            st.session_state.nom_df,
            st.session_state.learned_mappings,
            multiply_packs=multiply_flag
        )

        edited_df = st.data_editor(
            result_df,
            use_container_width=True,
            hide_index=True,
            num_rows="dynamic"
        )

        output = io.BytesIO()
        export_cols = ["Артикул", "Артикулен номер", "Количество", "Доставна цена без ДДС"]
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            edited_df[export_cols].to_excel(writer, index=False, sheet_name="Import_ICASH")
        output.seek(0)

        st.download_button(
            label="📥 Изтегли Excel за I-CASH",
            data=output,
            file_name="icash_import.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
    except Exception as e:
        st.error(f"Грешка при обработка на фактурата: {e}")
