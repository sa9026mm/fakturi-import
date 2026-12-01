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

def optimize_image(img_file, max_size=1600):
    image = Image.open(img_file)
    if image.mode in ("RGBA", "P"):
        image = image.convert("RGB")
    if max(image.size) > max_size:
        image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    return image

def generate_with_fallback(client, image, prompt):
    available = [
        m.name.replace("models/", "")
        for m in client.models.list()
        if "gemini" in m.name and ("flash" in m.name.lower() or "pro" in m.name.lower()) and "image" not in m.name.lower() and "audio" not in m.name.lower()
    ]
    models_to_try = sorted(available, key=lambda x: ("lite" in x.lower(), "pro" in x.lower()))
    last_error = None
    for model_name in models_to_try:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=,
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
    api_key = st.text_input("Google Gemini API Key", value=secret_key, type="password", help="Вземете безплатен ключ от ://google.com")
    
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
    default_rules = (
        "- Всички разфасовки 3л на Шато Карнобат влизат под Арт № 10.\n"
        "- Всички сортове Вино Сайкъл 750мл влизат под Арт № 18.\n"
        "- Трапезна вода Сердика липсва в номенклатурата -> остави Арт № празен ''.\n"
        "- Ако артикулът е фактуриран на кутия/чувал (напр. 'кутия х 10бр.'), умножи количеството по бройките в кутията и раздели единичната цена.\n"
        "- При бонус редове (100% отстъпка или 0.00 сума) единичната цена без ДДС е 0.0."
    )
    custom_rules = st.text_area("Правила за съответствия и изключения:", value=default_rules, height=200)

uploaded_images = st.file_uploader("Качете снимки на фактури", type=["jpg", "jpeg", "png", "webp"], accept_multiple_files=True)

if st.button("🚀 Генерирай файлове за импорт", type="primary"):
    if not api_key:
        st.error("Моля, въведете вашия Gemini API Key в лявото меню!")
    elif df_nomen is None:
        st.error("Моля, качете файла с номенклатурата в лявото меню!")
    elif not uploaded_images:
        st.warning("Моля, качете поне една снимка на фактура!")
    else:
        df_clean = df_nomen.copy()
        df_clean['Арт №'] = df_clean['Арт №'].astype(str).str.replace(r'\.0$', '', regex=True)
        nomen_text = df_clean[['Арт №', 'Име на артикул', 'Баркод']].fillna('').to_csv(index=False)

        client = genai.Client(api_key=api_key)

        for img_file in uploaded_images:
            with st.spinner(f"Обработка на {img_file.name}..."):
                image = optimize_image(img_file)
                
                prompt = f"""
                Ти си експерт по складово заприхождаване.
                Анализирай снимката на фактурата и напасни всеки ред към предоставената НОМЕНКЛАТУРА.
                Изчисли крайната единична цена БЕЗ ДДС (ако в колоната на фактурата цената е с ДДС, раздели я на 1.20; ако има отстъпка, приложи я).
                
                СПЕЦИАЛНИ ПРАВИЛА:
                {custom_rules}
                
                НОМЕНКЛАТУРА (Арт №, Име на артикул, Баркод):
                {nomen_text}
                """

                try:
                    response, used_model = generate_with_fallback(client, image, prompt)
                    data = json.loads(response.text)
                    st.subheader(f"📄 Фактура № {data['doc_number']} (Валута: {data['currency']}) — модел: {used_model}")
                    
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
                    
                    df_full = pd.DataFrame(import_rows)
                    edited_df = st.data_editor(df_full, num_rows="dynamic", key=f"ed_{img_file.name}", use_container_width=True)
                    export_df = edited_df.drop(columns=["_Проверка (Фактура -> Номенклатура)"])

                    output = io.BytesIO()
                    with pd.ExcelWriter(output, engine='openpyxl') as writer:
                        export_df.to_excel(writer, index=False)
                    
                    st.download_button(
                        label=f"⬇️ Изтегли Import_{data['doc_number']}.xlsx",
                        data=output.getvalue(),
                        file_name=f"Import_{data['doc_number']}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        key=f"dl_{img_file.name}"
                    )
                    st.divider()

                except Exception as e:
                    st.error(f"Грешка при обработка на {img_file.name}: {e}")
Използвайте кода внимателно.
2. Отворете app.py в GitHub в режим на редакция.
3. Кликнете вътре в текстовото поле на редактора, натиснете Ctrl + A (избери всичко) ➡️ Ctrl + V (постави новия код).
4. Натиснете зеления бутон Commit changes... горе вдясно (и потвърдете в прозорчето).
5. Върнете се в fakturi-import.streamlit.app, презаредете страницата (F5) и пуснете фактурата.
Копирайте целия код с бутона Copy, заменете съдържанието на app.py в GitHub чрез Ctrl + A и Ctrl + V и ми кажете как мина тестът на сайта!
Отговорите на AI може да съдържат грешки. Научете повече
