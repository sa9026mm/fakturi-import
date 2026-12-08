import streamlit as st
import pandas as pd

st.set_page_config(
    page_title="Моето Приложение",
    page_icon="🚀",
    layout="wide"
)

def main():
    st.title("🚀 Моето уеб приложение")
    st.write("Добре дошли! Това е базовият файл `app.py`, готов за надграждане.")

    with st.sidebar:
        st.header("Настройки")
        user_name = st.text_input("Вашето име", value="Потребител")
        option = st.selectbox("Изберете режим", ["Преглед", "Анализ на данни", "Настройки"])

    st.subheader(f"Здравей, {user_name}!")
    st.info(f"Текущ избран режим: **{option}**")

    uploaded_file = st.file_uploader("Качете файл (CSV или Excel)", type=["csv", "xlsx"])
    if uploaded_file is not None:
        if uploaded_file.name.endswith(".csv"):
            df = pd.read_csv(uploaded_file)
        else:
            df = pd.read_excel(uploaded_file)
        st.success("Файлът е зареден успешно!")
        st.dataframe(df, use_container_width=True)

if __name__ == "__main__":
    main()
