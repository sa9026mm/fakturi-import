import os
import time
import streamlit as st
from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.genai.errors import APIError

load_dotenv()

st.set_page_config(
    page_title="AI Studio Pro Assistant",
    page_icon="✨",
    layout="wide"
)

st.title("✨ AI Studio Pro (Платен план / Billing Tier)")
st.caption("Оптимизиран за платени акаунти в Google AI Studio с високи лимити (RPM/TPM), без изкуствено забавяне.")

with st.sidebar:
    st.header("⚙️ Настройки")
    api_key = st.text_input(
        "Gemini API Key",
        value=os.getenv("GEMINI_API_KEY", ""),
        type="password",
        help="Въведете вашия API ключ от Google AI Studio с активиран Billing."
    )
    
    model_name = st.selectbox(
        "Модел",
        options=[
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "gemini-2.0-flash"
        ],
        index=0,
        help="gemini-2.5-flash е най-бърз и икономичен. gemini-2.5-pro е за сложни задачи и код."
    )
    
    temperature = st.slider("Креативност (Temperature)", 0.0, 2.0, 0.7, 0.1)
    max_tokens = st.number_input("Макс. изходни токени", min_value=256, max_value=65536, value=8192, step=512)
    
    system_instruction = st.text_area(
        "Системна инструкция (System Prompt)",
        value="Ти си полезен, точен и интелигентен AI асистент. Отговаряй на български език ясно и структурирано.",
        height=120
    )
    
    if st.button("🗑️ Изчисти чата", use_container_width=True):
        st.session_state.messages = []
        st.rerun()

if "messages" not in st.session_state:
    st.session_state.messages = []

for message in st.session_state.messages:
    with st.chat_message(message["role"]):
        st.markdown(message["content"])

def generate_with_retry(client, model, contents, config, retries=3):
    for attempt in range(retries):
        try:
            return client.models.generate_content_stream(
                model=model,
                contents=contents,
                config=config
            )
        except APIError as e:
            if e.code in (429, 503) and attempt < retries - 1:
                time.sleep(2 ** attempt)
                continue
            raise e

if prompt := st.chat_input("Напишете вашето съобщение тук..."):
    if not api_key:
        st.error("⚠️ Моля, въведете валиден Gemini API ключ в страничното меню.")
        st.stop()

    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    client = genai.Client(api_key=api_key)
    
    api_contents = []
    for msg in st.session_state.messages:
        role = "user" if msg["role"] == "user" else "model"
        api_contents.append(
            types.Content(
                role=role,
                parts=[types.Part.from_text(text=msg["content"])]
            )
        )

    config = types.GenerateContentConfig(
        temperature=temperature,
        max_output_tokens=int(max_tokens),
        system_instruction=system_instruction if system_instruction.strip() else None
    )

    with st.chat_message("assistant"):
        message_placeholder = st.empty()
        full_response = ""
        try:
            response_stream = generate_with_retry(client, model_name, api_contents, config)
            for chunk in response_stream:
                if chunk.text:
                    full_response += chunk.text
                    message_placeholder.markdown(full_response + "▌")
            message_placeholder.markdown(full_response)
            st.session_state.messages.append({"role": "assistant", "content": full_response})
        except APIError as e:
            st.error(f"❌ API грешка ({e.code}): {e.message}")
        except Exception as e:
            st.error(f"❌ Възникна неочаквана грешка: {str(e)}")
