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
    pieces_per_pack: int = Field(default=1, description="Pieces per pack ONLY if the price is for a whole box/pack and needs to be split into single pieces. If the invoice already lists single-piece unit price (like Coca-Cola '1,0 PET X6' where qty=6 and unit price is ~1.17), return 1")
    unit_price_no_vat: float = Field(description="Final unit price WITHOUT VAT for 1 single piece after all discounts. Divide by 1.20 if price includes VAT. 0.0 if bonus/free")

class InvoiceData(BaseModel):
    doc_number: str = Field(description="Invoice or delivery note number")
    currency: str = Field(default="EUR", description="Currency: 'EUR' or 'BGN'")
    rows: list[InvoiceRow]

class CandidateMatch(BaseModel):
    row_index: int = Field(description="Index of the invoice row")
    matched_art_no: str = Field(description="Exact Art No from the candidates list, or empty string '' if none of the candidates match")
    matched_name: str = Field(default="", description="Exact name of the matched item from the candidates list")

class BatchMatchResult(BaseModel):
    matches: list[CandidateMatch]

def prepare_file(uploaded_file, max_size=1600):
    if uploaded_file.name.lower().endswith(".pdf"):
        return types.Part.from_bytes(data=uploaded_file.getvalue(), mime_type="application/pdf")
    image = Image.open(uploaded_file)
    if image.mode in ("RGBA", "P"):
        image = image.convert("RGB")
    if max(image.size) > max_size:
        image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    return image

SYNONYMS = {
    "капи": "cappy",
    "cappy": "капи",
    "зиро": "zero",
    "zero": "зиро",
    "джой": "joy",
    "joy": "джой",
    "фанта": "fanta",
    "fanta": "фанта",
    "кока": "coca",
    "coca": "кока",
    "кола": "cola",
    "cola": "кола",
    "спрайт": "sprite",
    "sprite": "спрайт",
    "швепс": "schweppes",
    "schweppes": "швепс",
    "банка": "bankya",
    "банкя": "bankya",
    "bankya": "банкя",
    "фюз": "fuzetea",
    "fuzetea": "фюз",
    "монстър": "monster",
    "monster": "монстър",
}

NOISE_WORDS = {"pet", "rgb", "ow", "nr", "промо", "promo", "бут", "бутилка", "стек", "кутия", "бр"}

def normalize_text(s):
    s = str(s).lower().replace(",", ".")
    s = re.sub(r'x\s*\d+\b', ' ', s)
    s = re.sub(r'\b(\d+(?:\.\d+)?)\s*(мл|ml|л|l|гр|г|g|кг|kg)\b', r'\1\2', s)
    s = re.sub(r'\b1\.0\b', '1л', s)
    s = re.sub(r'\b2\.0\b', '2л', s)
    s = re.sub(r'\b0\.5\b', '500мл', s)
    s = re.sub(r'\b0\.33\b', '330мл', s)
    s = re.sub(r'\b0\.25\b', '250мл', s)
    s = re.sub(r'\b1\.5\b', '1.5л', s)
    s = re.sub(r'[^а-яa-z0-9\s\.]', ' ', s)
    tokens = []
    for t in s.split():
        t = t.strip(".")
        if not t or t in NOISE_WORDS:
            continue
        tokens.append(t)
    return " ".join(tokens)

def expand_tokens(norm_str):
    base = set(norm_str.split())
    expanded = set(base)
    for t in base:
        if t in SYNONYMS:
            expanded.add(SYNONYMS[t])
        if t == "1л":
            expanded.update({"1000мл", "1l"})
        elif t == "1.5л":
            expanded.update({"1500мл", "1.5l"})
        elif t == "2л":
            expanded.update({"2000мл", "2l"})
        elif t == "500мл":
            expanded.update({"0.5л", "0.5l"})
        elif t == "330мл":
            expanded.update({"0.33л", "0.33l"})
    return expanded

def get_top_candidates(doc_name, df_nomen, top_k=15):
    name_norm = normalize_text(doc_name)
    doc_tokens = expand_tokens(name_norm)
    if not doc_tokens:
        return []

    scored = []
    for _, row in df_nomen.iterrows():
        nomen_tokens = row['_tokens']
        if not nomen_tokens:
            continue
        common = len(doc_tokens & nomen_tokens)
        if common == 0:
            continue
        token_score = common / max(len(doc_tokens), len(nomen_tokens))
        seq_score = SequenceMatcher(None, name_norm, row['_norm']).ratio()
        score = 0.65 * token_score + 0.35 * seq_score
        if score >= 0.22:
            scored.append((score, int(row['_art']), row['Име на артикул']))

    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[:top_k]

def generate_with_fallback(client, contents_list, schema):
    models_to_try = ["gemini-3.1-flash-lite", "gemini-2.5-flash"]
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
    if os.path.exists("rules.txt"):
        with open("rules.txt", "r", encoding="utf-8") as f:
            default_rules = f.read()
        st.caption("✅ Заредени от rules.txt")
    else:
        default_rules = ""
    custom_rules = st.text_area("Правила за съответствия и изключения:", value=default_rules, height=160)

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

if "processed_docs" not in st.session_state:
    st.session_state["processed_docs"] = []

uploaded_images = st.file_uploader("Качете снимки или PDF на фактури", type=["jpg", "jpeg", "png", "webp", "pdf"], accept_multiple_files=True)

if st.button("🚀 Генерирай файлове за импорт", type="primary"):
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
        df_clean['_bc'] = df_clean['Баркод'].fillna('').astype(str).str.replace(r'\D', '', regex=True)
        df_clean['_norm'] = df_clean['Име на артикул'].fillna('').apply(normalize_text)
        df_clean['_tokens'] = df_clean['_norm'].apply(expand_tokens)

        client = genai.Client(api_key=api_key)

        for img_file in uploaded_images:
            with st.spinner(f"Обработка на {img_file.name}..."):
                content_item = prepare_file(img_file)
                ocr_prompt = "Extract all product rows from this Bulgarian invoice or delivery note. Return doc_number, currency (EUR or BGN), and for every row: exact doc_name, barcode if present, raw_qty, pieces_per_pack (use 1 if the invoice already shows unit price per single bottle/piece even if name says X6), and final unit_price_no_vat for 1 single piece after discounts (divide by 1.20 if price has VAT, 0.0 if bonus)."
                try:
                    response, used_model = generate_with_fallback(client, [content_item, ocr_prompt], InvoiceData)
                    data = json.loads(response.text)
                    rows = data.get('rows', [])

                    unresolved_lines = []
                    resolved_map = {}

                    for i, r in enumerate(rows):
                        doc_name = r.get('doc_name', '')
                        name_norm = normalize_text(doc_name)
                        barcode_clean = re.sub(r'\D', '', str(r.get('barcode', '') or ''))

                        if "шато карнобат" in name_norm and ("3л" in name_norm or "3l" in name_norm):
                            resolved_map[i] = (10.0, "Правило: Шато Карнобат 3л (Арт № 10)")
                            continue
                        if "сайкъл" in name_norm and ("750" in name_norm or "0.75" in name_norm):
                            resolved_map[i] = (18.0, "Правило: Вино Сайкъл 750мл (Арт № 18)")
                            continue
                        if "сердика" in name_norm and "вода" in name_norm:
                            resolved_map[i] = (None, "Правило: Липсва в номенклатурата")
                            continue

                        if len(barcode_clean) >= 8 and 'Баркод' in df_clean.columns:
                            bc_matches = df_clean[df_clean['_bc'] == barcode_clean]
                            if not bc_matches.empty:
                                row_m = bc_matches.iloc[0]
                                resolved_map[i] = (float(row_m['_art']), f"[Баркод] {row_m['Име на артикул']}")
                                continue

                        cands = get_top_candidates(doc_name, df_clean, top_k=15)
                        if cands:
                            cand_str = "; ".join([f"{art}: {nm}" for _, art, nm in cands])
                            unresolved_lines.append(f"Row {i}: '{doc_name}' -> Candidates: [{cand_str}]")
                        else:
                            resolved_map[i] = (None, "Не е намерен в номенклатурата")

                    if unresolved_lines:
                        rules_flat = " | ".join([line.strip() for line in custom_rules.splitlines() if line.strip()])
                        match_prompt = (
                            "Match each invoice product row to the exact Art No from its Candidates list. "
                            "Ignore packaging noise like 'PET', 'X6', 'ПРОМО'. Match Cyrillic/Latin brands (e.g. 'КАПИ' = 'Cappy', 'ЗИРО' = 'Zero', '1,0' = '1л', '1,5' = '1.5л'). "
                            f"Special rules: {rules_flat}. "
                            "If none of the candidates is the same product and volume, return empty string ''. "
                            + " || ".join(unresolved_lines)
                        )
                        try:
                            m_resp, _ = generate_with_fallback(client, [match_prompt], BatchMatchResult)
                            m_data = json.loads(m_resp.text)
                            for m in m_data.get('matches', []):
                                r_idx = m.get('row_index')
                                art_str = str(m.get('matched_art_no', '')).strip()
                                if art_str.isdigit():
                                    resolved_map[r_idx] = (float(art_str), f"[AI] {m.get('matched_name', '')}")
                                else:
                                    resolved_map[r_idx] = (None, "Не е намерен в номенклатурата")
                        except Exception:
                            pass

                    import_rows = []
                    for i, r in enumerate(rows):
                        qty = float(r.get('raw_qty', 1)) * float(r.get('pieces_per_pack', 1))
                        price_no_vat = round(float(r.get('unit_price_no_vat', 0.0)), 4)
                        price_with_vat = round(price_no_vat * 1.20, 4)
                        art_no, match_info = resolved_map.get(i, (None, "Не е намерен в номенклатурата"))
                        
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
