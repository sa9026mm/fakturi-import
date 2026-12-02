import streamlit as st
import pandas as pd
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from PIL import Image
import io
import json
import os
import time
from icash_api import ICashClient

st.set_page_config(page_title="Импорт на фактури", page_icon="🧾", layout="wide")
st.title("🧾 Автоматичен импорт на фактури в 12-колонен шаблон")

class InvoiceRow(BaseModel):
    doc_name: str = Field(description="Точно наименование на артикула от фактурата")
    barcode: str = Field(default="", description="Баркод/EAN ако е изписан на фактурата, иначе празно")
    raw_qty: float = Field(description="Количеството по фактура")
    pieces_per_pack: int = Field(default=1, description="Брой единични бройки в опаковка, ако е фактурирано на кутия/стекове/чувал. Иначе 1")
    unit_price_no_vat: float = Field(description="Крайна единична цена БЕЗ ДДС за 1 единична бройка след всички отстъпки. Ако на фактурата цената е с ДДС, раздели на 1.20. Ако е бонус/100% отстъпка -> 0.0")
    matched_art_no: str = Field(description="Точният Арт № от предоставената номенклатура (само числото, без .0). Ако артикулът липсва в номенклатурата, остави празно ''")
    matched_nomen_name: str = Field(default="", description="Името на артикула от номенклатурата за визуална проверка на екрана")

class InvoiceData(BaseModel):
    doc_number: str = Field(description="Номер на фактурата или стоковата разписка")
    currency: str = Field(default="EUR", description="Валута на документа: 'EUR' или 'BGN'")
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

def generate_with_fallback(client, content_item, prompt):
    models_to_try = ["gemini-3.1-flash-lite", "gemini-2.5-flash"]
    last_error = None
    for model_name in models_to_try:
        st.toast(f"Пробвам с модел: {model_name}...")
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
                    time.sleep(3)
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
    icash_url = st.text_input("I-CASH API URL", value="https://icash.bg")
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
        df_clean['Арт №'] = df_clean['Арт №'].astype(str).str.replace(r'\.0$', '', regex=True)
        nomen_text = df_clean[['Арт №', 'Име на артикул', 'Баркод']].fillna('').to_csv(index=False)

        client = genai.Client(api_key=api_key)

        for img_file in uploaded_images:
            with st.spinner(f"Обработка на {img_file.name}..."):
                content_item = prepare_file(img_file)
                prompt = f"""
                Ти си експерт по складово заприхождаване.
                Анализирай документа и напасни всеки ред към предоставената НОМЕНКЛАТУРА.
                Изчисли крайната единична цена БЕЗ ДДС (ако в колоната на фактурата цената е с ДДС, раздели я на 1.20; ако има отстъпка, приложи я).
                
                СПЕЦИАЛНИ ПРАВИЛА:
                {custom_rules}
                
                НОМЕНКЛАТУРА (Арт №, Име на артикул, Баркод):
                {nomen_text}
                """
                try:
                    response, used_model = generate_with_fallback(client, content_item, prompt)
                    data = json.loads(response.text)
                    import_rows = []
                    for r in data['rows']:
                        qty = float(r['raw_qty'] * r['pieces_per_pack'])
                        price_no_vat = round(float(r['unit_price_no_vat']), 4)
                        price_with_vat = round(price_no_vat * 1.20, 4)
                        art_no = float(r['matched_art_no']) if str(r.get('matched_art_no', '')).strip().isdigit() else None
                        
                        import_rows.append({
                            "Артикул": "",
                            "Баркод": r.get('barcode', ''),
                            "Kоличество": qty,
                            "Доставна цена с ДДС": price_with_vat,
                            "Доставна цена без ДДС": price_no_vat,
                            "Валута": data['currency'],
                            "Артикулен номер": art_no,
                            "Данъчна група": "",
                            "Мерна ед.": "",
                            "Референтен номер на операцията": "",
                            "Партида": "",
                            "Най-добър до (само за доставка)": "",
                            "_Проверка (Фактура -> Номенклатура)": f"{r['doc_name']}  ➡️  {r.get('matched_nomen_name', '')}"
                        })
                    st.session_state["processed_docs"].append({
                        "file_name": img_file.name,
                        "doc_number": data["doc_number"],
                        "currency": data["currency"],
                        "used_model": used_model,
                        "df": pd.DataFrame(import_rows)
                    })
                except Exception as e:
                    st.error(f"Грешка при обработка на {img_file.name}: {e}")

for idx, doc in enumerate(st.session_state["processed_docs"]):
    st.subheader(f"📄 Фактура № {doc['doc_number']} (Валута: {doc['currency']}) — модел: {doc['used_model']}")
    edited_df = st.data_editor(doc["df"], num_rows="dynamic", key=f"ed_{idx}_{doc['file_name']}", use_container_width=True)
import streamlit as st
import pandas as pd
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from PIL import Image
import io
import json
import os
import time
from icash_api import ICashClient

st.set_page_config(page_title="Импорт на фактури", page_icon="🧾", layout="wide")
st.title("🧾 Автоматичен импорт на фактури в 12-колонен шаблон")

class InvoiceRow(BaseModel):
    doc_name: str = Field(description="Точно наименование на артикула от фактурата")
    barcode: str = Field(default="", description="Баркод/EAN ако е изписан на фактурата, иначе празно")
    raw_qty: float = Field(description="Количеството по фактура")
    pieces_per_pack: int = Field(default=1, description="Брой единични бройки в опаковка, ако е фактурирано на кутия/стекове/чувал. Иначе 1")
    unit_price_no_vat: float = Field(description="Крайна единична цена БЕЗ ДДС за 1 единична бройка след всички отстъпки. Ако на фактурата цената е с ДДС, раздели на 1.20. Ако е бонус/100% отстъпка -> 0.0")
    matched_art_no: str = Field(description="Точният Арт № от предоставената номенклатура (само числото, без .0). Ако артикулът липсва в номенклатурата, остави празно ''")
    matched_nomen_name: str = Field(default="", description="Името на артикула от номенклатурата за визуална проверка на екрана")

class InvoiceData(BaseModel):
    doc_number: str = Field(description="Номер на фактурата или стоковата разписка")
    currency: str = Field(default="EUR", description="Валута на документа: 'EUR' или 'BGN'")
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

def generate_with_fallback(client, content_item, prompt):
    models_to_try = ["gemini-3.1-flash-lite", "gemini-2.5-flash"]
    last_error = None
    for model_name in models_to_try:
        st.toast(f"Пробвам с модел: {model_name}...")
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
                    time.sleep(3)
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
    icash_url = st.text_input("I-CASH API URL", value="https://icash.bg")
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
        df_clean['Арт №'] = df_clean['Арт №'].astype(str).str.replace(r'\.0$', '', regex=True)
        nomen_text = df_clean[['Арт №', 'Име на артикул', 'Баркод']].fillna('').to_csv(index=False)

        client = genai.Client(api_key=api_key)

        for img_file in uploaded_images:
            with st.spinner(f"Обработка на {img_file.name}..."):
                content_item = prepare_file(img_file)
                prompt = f"""
                Ти си експерт по складово заприхождаване.
                Анализирай документа и напасни всеки ред към предоставената НОМЕНКЛАТУРА.
                Изчисли крайната единична цена БЕЗ ДДС (ако в колоната на фактурата цената е с ДДС, раздели я на 1.20; ако има отстъпка, приложи я).
                
                СПЕЦИАЛНИ ПРАВИЛА:
                {custom_rules}
                
                НОМЕНКЛАТУРА (Арт №, Име на артикул, Баркод):
                {nomen_text}
                """
                try:
                    response, used_model = generate_with_fallback(client, content_item, prompt)
                    data = json.loads(response.text)
                    import_rows = []
                    for r in data['rows']:
                        qty = float(r['raw_qty'] * r['pieces_per_pack'])
                        price_no_vat = round(float(r['unit_price_no_vat']), 4)
                        price_with_vat = round(price_no_vat * 1.20, 4)
                        art_no = float(r['matched_art_no']) if str(r.get('matched_art_no', '')).strip().isdigit() else None
                        
                        import_rows.append({
                            "Артикул": "",
                            "Баркод": r.get('barcode', ''),
                            "Kоличество": qty,
                            "Доставна цена с ДДС": price_with_vat,
                            "Доставна цена без ДДС": price_no_vat,
                            "Валута": data['currency'],
                            "Артикулен номер": art_no,
                            "Данъчна група": "",
                            "Мерна ед.": "",
                            "Референтен номер на операцията": "",
                            "Партида": "",
                            "Най-добър до (само за доставка)": "",
                            "_Проверка (Фактура -> Номенклатура)": f"{r['doc_name']}  ➡️  {r.get('matched_nomen_name', '')}"
                        })
                    st.session_state["processed_docs"].append({
                        "file_name": img_file.name,
                        "doc_number": data["doc_number"],
                        "currency": data["currency"],
                        "used_model": used_model,
                        "df": pd.DataFrame(import_rows)
                    })
                except Exception as e:
                    st.error(f"Грешка при обработка на {img_file.name}: {e}")

for idx, doc in enumerate(st.session_state["processed_docs"]):
    st.subheader(f"📄 Фактура № {doc['doc_number']} (Валута: {doc['currency']}) — модел: {doc['used_model']}")
    edited_df = st.data_editor(doc["df"], num_rows="dynamic", key=f"ed_{idx}_{doc['file_name']}", use_container_width=True)
