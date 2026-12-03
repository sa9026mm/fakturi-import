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
from difflib import SequenceMatcher
from icash_api import ICashClient

st.set_page_config(page_title="Импорт на фактури", page_icon="🧾", layout="wide")
st.title("🧾 Автоматичен импорт на фактури в 12-колонен шаблон")

class InvoiceRow(BaseModel):
    doc_name: str = Field(description="Exact product name from the invoice")
    barcode: str = Field(default="", description="Barcode/EAN if printed on invoice, otherwise empty")
    raw_qty: float = Field(description="Quantity on the invoice")
    pieces_per_pack: int = Field(default=1, description="Pieces per pack if billed by box/pack (e.g. 'кутия х 10бр' -> 10), otherwise 1")
    unit_price_no_vat: float = Field(description="Final unit price WITHOUT VAT for 1 single piece after all discounts. Invoice prices are ALREADY WITHOUT VAT - DO NOT divide by 1.20. 0.0 if bonus/free")

class InvoiceData(BaseModel):
    doc_number: str = Field(description="Invoice or delivery note number")
    currency: str = Field(default="EUR", description="Currency: 'EUR' or 'BGN'")
    rows: list[InvoiceRow]

def prepare_file(uploaded_file, max_size=1600):
    if uploaded_file.name.lower().endswith(".pdf"):
        return types.Part.from_bytes(data=uploaded_file.getvalue(), mime_type="application/pdf")
    image = Image.open(uploaded_file)
    if image.mode in ("RGBA", "P"):
        image = image.convert("RGB")
    if max(image.size) > max_size:
        image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    return image

def normalize_text(s):
    s = str(s).lower()
    s = s.replace(",", ".")
    s = re.sub(r'\b(pet|x\d+|промо|promo|кен|can|бут|бутилка|стек)\b', ' ', s)
    s = s.replace("капи", "cappy").replace("зиро", "zero").replace("джой", "joy").replace("фанта", "fanta").replace("кока кола", "coca cola")
    s = re.sub(r'(\d+(?:\.\d+)?)\s*(мл|ml|л|l|гр|г|g|кг|kg|бр)?', r'\1\2', s)
    s = re.sub(r'[^а-яa-z0-9\s\.]', ' ', s)
    return " ".join(s.split())

def match_item_locally(doc_name, barcode, df_nomen, custom_rules):
    name_norm = normalize_text(doc_name)
    raw_lower = str(doc_name).lower().strip()
    barcode_clean = re.sub(r'\D', '', str(barcode or ''))

    for line in custom_rules.splitlines():
        m = re.search(r'-(.+?)->.*?(\d+)', line)
        if m:
            kw_raw = m.group(1).strip().lower()
            kw_norm = normalize_text(kw_raw)
            if (kw_raw and kw_raw in raw_lower) or (kw_norm and kw_norm in name_norm):
                art = float(m.group(2))
                return art, f"Правило (Арт № {int(art)})"

    if "шато карнобат" in name_norm and ("3л" in name_norm or "3" in name_norm):
        return 10.0, "Правило: Шато Карнобат 3л (Арт № 10)"
    if "сайкъл" in name_norm and ("750" in name_norm or "0.75" in name_norm):
        return 18.0, "Правило: Вино Сайкъл 750мл (Арт № 18)"
    if "сердика" in name_norm and "вода" in name_norm:
        return None, "Правило: Липсва в номенклатурата"

    if len(barcode_clean) >= 6 and 'Баркод' in df_nomen.columns:
        bc_matches = df_nomen[df_nomen['_bc'] == barcode_clean]
        if not bc_matches.empty:
            row = bc_matches.iloc[0]
            return float(row['_art']), f"[Баркод] {row['Име на артикул']}"

    doc_tokens = set(name_norm.split())
    if not doc_tokens:
        return None, "Неразпознат"

    best_score = 0.0
    best_row = None

    for _, row in df_nomen.iterrows():
        nomen_norm = row['_norm']
        nomen_tokens = row['_tokens']
        if not nomen_tokens:
            continue
        common = len(doc_tokens & nomen_tokens)
        if common == 0:
            continue
        token_score = common / max(len(doc_tokens), len(nomen_tokens))
        seq_score = SequenceMatcher(None, name_norm, nomen_norm).ratio()
        score = 0.65 * token_score + 0.35 * seq_score
        if score > best_score:
            best_score = score
            best_row = row

    if best_row is not None and best_score >= 0.42:
        return float(best_row['_art']), f"[{int(best_score*100)}%] {best_row['Име на артикул']}"

    return None, "Не е намерен в номенклатурата"

def generate_with_fallback(client, content_item, prompt):
    models_to_try = ["gemini-3.1-flash-lite", "gemini-2.5-flash"]
    last_error = None
    for model_name in models_to_try:
        st.toast(f"Разчитам фактурата с {model_name}...")
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=list((content_item, prompt)),
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=InvoiceData,
                        temperature=0.1,
                    ),
                )
                return response, model_name
            except Exception as e:
                last_error = e
                err_str = str(e)
                if "503" in err_str or "429" in err_str or "overloaded" in err_str.lower() or "demand" in err_str.lower():
                    time.sleep(2)
                    continue
                else:
                    break
    raise last_error

if "rules_text" not in st.session_state:
    if os.path.exists("rules.txt"):
        with open("rules.txt", "r", encoding="utf-8") as f:
            st.session_state["rules_text"] = f.read()
    else:
        st.session_state["rules_text"] = ""

with st.sidebar:
    st.header("⚙️ Настройки")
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
    custom_rules = st.text_area("Правила за съответствия и изключения:", key="rules_text", height=160)
    st.download_button(
        label="📥 Изтегли обновения rules.txt",
        data=st.session_state["rules_text"].encode("utf-8"),
        file_name="rules.txt",
        mime="text/plain"
    )

    st.divider()
    st.subheader("3. Връзка с I-CASH (Чернова)")
    icash_url = st.text_input("I-CASH API URL", value="https://v4.icash.bg/clientapi/v1")
    icash_api_key = st.secrets.get("ICASH_API_KEY", "") if hasattr(st, "secrets") else ""
    icash_secret = st.secrets.get("ICASH_SECRET_KEY", "") if hasattr(st, "secrets") else ""
    icash_stock = st.secrets.get("ICASH_STOCK_ID", "") if hasattr(st, "secrets") else ""
    icash_user = st.secrets.get("ICASH_USER_ID", "2") if hasattr(st, "secrets") else "2"

    if st.button("🔌 Свържи се с I-CASH"):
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
                    st.success("✅ Успешна връзка с I-CASH!")
                else:
                    st.error(f"Грешка при вход: {info}")
            except Exception as e:
                st.error(f"Грешка при връзка с {icash_url}: {e}")

df_clean = None
nomen_options = []
nomen_art_map = {}
nomen_name_map = {}

if df_nomen is not None:
    df_clean = df_nomen.copy()
    df_clean['_art'] = pd.to_numeric(df_clean['Арт №'], errors='coerce')
    df_clean = df_clean.dropna(subset=['_art'])
    df_clean['_bc'] = df_clean['Баркод'].fillna('').astype(str).str.replace(r'\D', '', regex=True)
    df_clean['_norm'] = df_clean['Име на артикул'].fillna('').apply(normalize_text)
    df_clean['_tokens'] = df_clean['_norm'].apply(lambda x: set(x.split()))
    for _, r_nom in df_clean.iterrows():
        a_int = int(r_nom['_art'])
        n_str = str(r_nom['Име на артикул'])
        label = f"{a_int} — {n_str}"
        nomen_options.append(label)
        nomen_art_map[label] = float(a_int)
        nomen_name_map[label] = n_str

if "processed_docs" not in st.session_state:
    st.session_state["processed_docs"] = []

uploaded_images = st.file_uploader("Качете снимки или PDF на фактури", type=["jpg", "jpeg", "png", "webp", "pdf"], accept_multiple_files=True)

if st.button("🚀 Генерирай файлове за импорт", type="primary"):
    if not api_key:
        st.error("Моля, въведете вашия Gemini API Key в лявото меню!")
    elif df_clean is None:
        st.error("Моля, качете файла с номенклатурата в лявото меню!")
    elif not uploaded_images:
        st.warning("Моля, качете поне една снимка или PDF на фактура!")
    else:
        st.session_state["processed_docs"] = []
        client = genai.Client(api_key=api_key)

        for img_file in uploaded_images:
            with st.spinner(f"Обработка на {img_file.name}..."):
                content_item = prepare_file(img_file)
                prompt = "Extract all product rows from this Bulgarian invoice or delivery note. Return doc_number, currency (EUR or BGN), and for every row: exact doc_name, barcode if present, raw_qty, pieces_per_pack (1 unless billed per box/pack), and unit_price_no_vat for 1 single piece after discounts. IMPORTANT: Unit prices on the invoice are ALREADY WITHOUT VAT - DO NOT divide by 1.20!"
                try:
                    response, used_model = generate_with_fallback(client, content_item, prompt)
                    data = json.loads(response.text)
                    import_rows = []
                    for r in data.get('rows', []):
                        qty = float(r.get('raw_qty', 1)) * float(r.get('pieces_per_pack', 1))
                        price_no_vat = round(float(r.get('unit_price_no_vat', 0.0)), 4)
                        price_with_vat = round(price_no_vat * 1.20, 4)
                        art_no, match_info = match_item_locally(r.get('doc_name', ''), r.get('barcode', ''), df_clean, st.session_state["rules_text"])
                        
                        import_rows.append({
                            "Артикул": "",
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
                            "_Проверка (Фактура -> Номенклатура)": f"{r.get('doc_name', '')}  ->  {match_info}"
                        })
                    st.session_state["processed_docs"].append({
                        "file_name": img_file.name,
                        "doc_number": data.get("doc_number", "0000"),
                        "currency": data.get("currency", "EUR"),
                        "used_model": used_model,
                        "df": pd.DataFrame(import_rows)
                    })
                except Exception as e:
                    st.error(f"Грешка при обработка на {img_file.name}: {e}")

for idx, doc in enumerate(st.session_state["processed_docs"]):
    st.subheader(f"📄 Фактура № {doc['doc_number']} (Валута: {doc['currency']}) — модел: {doc['used_model']}")

    if nomen_options and not doc["df"].empty:
        with st.container(border=True):
            st.markdown("**🔍 Бързо търсене в номенклатурата и запомняне занапред:**")
            c1, c2, c3 = st.columns([2, 3, 1.5])
            row_labels = [
                f"Ред {i+1}: {doc['df'].at[i, '_Проверка (Фактура -> Номенклатура)'].split('  ->  ')[0]}"
                for i in range(len(doc["df"]))
            ]
            with c1:
                selected_row_label = st.selectbox("1. Избери ред от фактурата", options=row_labels, key=f"sel_row_{idx}")
            with c2:
                selected_nomen = st.selectbox("2. Търси по име или Арт №", options=nomen_options, index=None, placeholder="Напиши част от име или номер...", key=f"sel_nom_{idx}")
            with c3:
                st.write("")
                st.write("")
                if st.button("💾 Приложи и запомни", key=f"save_rule_{idx}", use_container_width=True):
                    if selected_nomen:
                        r_idx = row_labels.index(selected_row_label)
                        raw_doc_name = doc["df"].at[r_idx, "_Проверка (Фактура -> Номенклатура)"].split("  ->  ")[0].strip()
                        chosen_art = nomen_art_map[selected_nomen]
                        chosen_name = nomen_name_map[selected_nomen]

                        doc["df"].at[r_idx, "Артикулен номер"] = chosen_art
                        doc["df"].at[r_idx, "_Проверка (Фактура -> Номенклатура)"] = f"{raw_doc_name}  ->  [Ръчно] {chosen_name}"

                        new_rule = f"- {raw_doc_name} -> влиза под Арт № {int(chosen_art)}"
                        if new_rule not in st.session_state["rules_text"]:
                            st.session_state["rules_text"] = (st.session_state["rules_text"].rstrip() + "\n" + new_rule).strip()
                            try:
                                with open("rules.txt", "w", encoding="utf-8") as f:
                                    f.write(st.session_state["rules_text"])
                            except Exception:
                                pass
                        st.rerun()

    edited_df = st.data_editor(doc["df"], num_rows="dynamic", key=f"ed_{idx}_{doc['file_name']}", use_container_width=True)
    export_df = edited_df.drop(columns=["_Проверка (Фактура -> Номенклатура)"])

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        export_df.to_excel(writer, index=False)
    
    st.download_button(
        label=f"⬇️ Изтегли Import_{doc['doc_number']}.xlsx",
        data=output.getvalue(),
        file_name=f"Import_{doc['doc_number']}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"dl_{idx}_{doc['file_name']}"
    )

    if "icash_client" in st.session_state:
        with st.expander(f"📤 Изпрати Фактура {doc['doc_number']} като ЧЕРНОВА в I-CASH", expanded=True):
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
                sup_id = st.selectbox("Доставчик (по избор)", options=sup_opts, format_func=lambda k: "Без избран доставчик" if k is None else f"{sup_map.get(k, '')}", key=f"sp_{idx}")

            if st.button(f"🚀 Запиши като ЧЕРНОВА в I-CASH", key=f"send_{idx}"):
                ok, res = st.session_state["icash_client"].create_draft_delivery(
                    store_id=store_id,
                    cash_register_id=reg_id,
                    contragent_id=sup_id,
                    doc_number=doc["doc_number"],
                    rows=edited_df.to_dict(orient="records")
                )
                if ok:
                    st.success(f"✅ Създадена е чернова на доставка № {res['OperationID']} в I-CASH! Добавени редове: {res['added_count']}.")
                    if res["skipped"]:
                        st.warning("Пропуснати редове (без Арт №): " + ", ".join(res["skipped"]))
                else:
                    st.error(res)
    st.divider()
