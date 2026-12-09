import base64
import hashlib
import io
import json
import os
import re
import time
import unicodedata
from difflib import SequenceMatcher

import pandas as pd
import requests
import streamlit as st
from google import genai
from google.genai import types
from PIL import Image

from icash_api import ICashClient

st.set_page_config(page_title="Автоматичен импорт на фактури към I-CASH", layout="wide")


def get_secret(name, default=""):
    try:
        if name in st.secrets:
            return str(st.secrets[name]).strip()
    except Exception:
        pass
    return os.environ.get(name, default).strip()


def normalize_text(text):
    if text is None:
        return ""
    s = str(text).lower().strip()
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"[^\w\sа-яА-Я0-9.,/-]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def extract_volume_tokens(text):
    s = normalize_text(text)
    tokens = set()
    for m in re.finditer(r"(\d+(?:[.,]\d+)?)\s*(мл|ml|л|l|гр|g|кг|kg)\b", s):
        num_str = m.group(1).replace(",", ".")
        unit = m.group(2)
        try:
            val = float(num_str)
        except ValueError:
            continue
        if unit in ("л", "l"):
            tokens.add(f"{int(round(val * 1000))}ml")
        elif unit in ("мл", "ml"):
            tokens.add(f"{int(round(val))}ml")
        elif unit in ("кг", "kg"):
            tokens.add(f"{int(round(val * 1000))}g")
        elif unit in ("гр", "g"):
            tokens.add(f"{int(round(val))}g")
    return tokens


def strip_pack_markers(text):
    s = str(text or "")
    s = re.sub(r"[/\\]\s*[хxXХ]\s*\d+\s*[/\\]?", " ", s)
    s = re.sub(r"[/\\]\s*\d+\s*бр\.?\s*(?:кутия|чувал|стек|кашон|дисплей|пакет)?\s*[/\\]?", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(?:каса|стек|кутия|чувал|кашон|дисплей)\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def extract_bulk_pack_multiplier(raw_name, qty, unit_price_no_vat):
    """
    Връща множител > 1 САМО когато фактурата таксува на групова опаковка
    (напр. '/ 25 БР. КУТИЯ', '/ 20 БР. чувал', 'кашон 24 бр.'), а в магазина
    се продава на единична бройка.
    """
    if not raw_name or qty <= 0 or unit_price_no_vat <= 0:
        return 1

    name_l = normalize_text(raw_name)

    # Търсим изрично означение за бройки в кутия/чувал/дисплей/кашон/стек
    patterns = [
        r"[/\\]\s*(\d{1,3})\s*бр\.?\s*(?:кутия|чувал|стек|кашон|дисплей|пакет)\b",
        r"\b(?:кутия|чувал|дисплей|кашон)\s*(?:от|по)?\s*(\d{1,3})\s*бр\.?\b",
        r"[/\\]\s*(\d{1,3})\s*бр\.?\s*$",
    ]
    pack_count = None
    for pat in patterns:
        m = re.search(pat, name_l, flags=re.IGNORECASE)
        if m:
            try:
                val = int(m.group(1))
                if 2 <= val <= 200:
                    pack_count = val
                    break
            except ValueError:
                pass

    if not pack_count:
        return 1

    # Проверка дали цената отговаря на цяла опаковка (напр. 1 бройка излиза между 0.02 и 2.50 EUR/BGN)
    implied_single_price = unit_price_no_vat / float(pack_count)
    if 0.02 <= implied_single_price <= 3.00 and qty <= 50:
        return pack_count

    return 1


def load_nomenclature(uploaded_file=None):
    df = None
    if uploaded_file is not None:
        fname = uploaded_file.name.lower()
        if fname.endswith(".csv"):
            df = pd.read_csv(uploaded_file)
        else:
            df = pd.read_excel(uploaded_file)
    else:
        for candidate in ["nomenklatura.xls", "nomenklatura.xlsx", "nomenklatura.csv"]:
            if os.path.exists(candidate):
                if candidate.endswith(".csv"):
                    df = pd.read_csv(candidate)
                else:
                    df = pd.read_excel(candidate)
                break

    if df is None or df.empty:
        return pd.DataFrame(columns=["art_no", "name", "norm_name", "tokens", "vol_tokens"])

    cols = [str(c).strip() for c in df.columns]
    df.columns = cols

    art_col = None
    name_col = None
    for c in cols:
        cl = c.lower()
        if art_col is None and any(k in cl for k in ["артикулен", "код", "номер", "inventory", "id", "art"]):
            art_col = c
        if name_col is None and any(k in cl for k in ["артикул", "наименование", "име", "стока", "name"]):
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
        toks = set(w for w in norm.split() if len(w) >= 2)
        vols = extract_volume_tokens(name_str)
        records.append({
            "art_no": art_str,
            "name": name_str,
            "norm_name": norm,
            "tokens": toks,
            "vol_tokens": vols,
        })
    return pd.DataFrame(records)


def load_rules():
    if os.path.exists("rules.txt"):
        with open("rules.txt", "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


def save_rules_local(rules_text):
    with open("rules.txt", "w", encoding="utf-8") as f:
        f.write(rules_text.strip() + "\n")


def push_file_to_github(file_path, content_str, commit_msg):
    token = get_secret("GITHUB_TOKEN")
    repo = get_secret("GITHUB_REPO", "sa9026mm/fakturi-import")
    branch = get_secret("GITHUB_BRANCH", "main")
    if not token:
        return False, "Липсва GITHUB_TOKEN в Streamlit Secrets."

    api_url = f"https://api.github.com/repos/{repo}/contents/{file_path}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    sha = None
    get_resp = requests.get(api_url, headers=headers, params={"ref": branch}, timeout=15)
    if get_resp.status_code == 200:
        sha = get_resp.json().get("sha")

    payload = {
        "message": commit_msg,
        "content": base64.b64encode(content_str.encode("utf-8")).decode("utf-8"),
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha

    put_resp = requests.put(api_url, headers=headers, json=payload, timeout=15)
    if put_resp.status_code in (200, 201):
        return True, "Успешно записано в GitHub!"
    return False, f"GitHub грешка ({put_resp.status_code}): {put_resp.text}"


def load_memory_map():
    if os.path.exists("learned_map.json"):
        try:
            with open("learned_map.json", "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_memory_map(mapping):
    with open("learned_map.json", "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False, indent=2)


def get_top_candidates(raw_item_name, nom_df, top_k=15):
    if nom_df.empty:
        return []
    cleaned = strip_pack_markers(raw_item_name)
    norm_q = normalize_text(cleaned)
    q_tokens = set(w for w in norm_q.split() if len(w) >= 2)
    q_vols = extract_volume_tokens(cleaned)

    scored = []
    for _, r in nom_df.iterrows():
        score = 0.0
        r_tokens = r["tokens"]
        r_vols = r["vol_tokens"]

        if q_tokens and r_tokens:
            overlap = len(q_tokens & r_tokens)
            score += (overlap / max(len(q_tokens), 1)) * 60.0

        if q_vols and r_vols:
            if q_vols & r_vols:
                score += 25.0
            else:
                score -= 15.0

        ratio = SequenceMatcher(None, norm_q, r["norm_name"]).ratio()
        score += ratio * 25.0
        scored.append((score, r["art_no"], r["name"]))

    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[:top_k]


def prepare_file_part(uploaded_file, max_size=2200):
    raw_bytes = uploaded_file.getvalue()
    fname = uploaded_file.name.lower()
    if fname.endswith(".pdf"):
        return types.Part.from_bytes(data=raw_bytes, mime_type="application/pdf")

    img = Image.open(io.BytesIO(raw_bytes))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_size:
        scale = max_size / float(max(w, h))
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")


def discover_available_models(client, preferred_model):
    """
    Открива реално наличните модели за текущия API ключ, за да няма 404 NOT_FOUND.
    """
    fallback_order = [
        preferred_model,
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-2.0-flash",
    ]
    # Премахваме дубликати със запазване на реда
    ordered = []
    for m in fallback_order:
        if m and m not in ordered:
            ordered.append(m)

    try:
        available = set()
        for m in client.models.list():
            m_name = getattr(m, "name", "") or ""
            short_name = m_name.replace("models/", "")
            methods = getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or []
            if not methods or "generateContent" in methods:
                if "gemini" in short_name and "embedding" not in short_name and "imagen" not in short_name:
                    available.add(short_name)

        if available:
            valid_ordered = [m for m in ordered if m in available]
            # Добавяме и други налични 2.5 или 2.0 модели като краен резерв
            for extra in sorted(available, reverse=True):
                if ("2.5-pro" in extra or "2.5-flash" in extra or "2.0-flash" in extra) and extra not in valid_ordered:
                    valid_ordered.append(extra)
            if valid_ordered:
                return valid_ordered
    except Exception:
        pass

    return ordered


def extract_invoice_with_gemini(client, file_part, preferred_model):
    prompt = """
Ти си прецизен счетоводен OCR асистент за български фактури.
Прочети таблицата със стоки на тази фактура БУКВАЛНО, ред по ред, от ляво надясно.

КРИТИЧНИ ПРАВИЛА ЗА ЧЕТЕНЕ НА ТАБЛИЦАТА:
1. Прочети всеки ред строго хоризонтално. НИКОГА не прехвърляй цена, количество или стойност от горен или долен ред върху съседен ред.
2. Ако на даден ред (напр. промоционален/бонус ред) колоните за единична цена и стойност са ПРАЗНИ или 0.00, запиши unit_price_no_vat = 0.0 и net_line_total = 0.0 за този ред, като запазиш точното му количество!
3. Препиши количеството (raw_qty) и единичната цена без ДДС (unit_price_no_vat) точно както са отпечатани на реда — не ги умножавай и не ги дели сам.
4. Извлечи от дъното на фактурата общата "Данъчна основа" (subtotal_no_vat), общия ДДС (total_vat), сумата за плащане (grand_total) и текста от реда "Словом" (currency_evidence).
5. Определи валутата ("EUR" или "BGN") според знаците €, EUR, лв., BGN и текста "Словом".

Върни САМО валиден JSON обект със следната структура:
{
  "supplier_name": "Име на доставчика",
  "supplier_eik": "ЕИК само цифри",
  "doc_number": "Номер на документа",
  "doc_date": "YYYY-MM-DD",
  "currency": "EUR или BGN",
  "currency_evidence": "текст от Словом / валута",
  "subtotal_no_vat": 0.0,
  "total_vat": 0.0,
  "grand_total": 0.0,
  "items": [
    {
      "raw_name": "Точното име от фактурата",
      "raw_qty": 0.0,
      "unit_price_no_vat": 0.0,
      "net_line_total": 0.0,
      "vat_rate": 20.0
    }
  ]
}
"""
    models_to_try = discover_available_models(client, preferred_model)
    last_err = ""

    for model_name in models_to_try:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[file_part, prompt],
                    config=types.GenerateContentConfig(
                        temperature=0.0,
                        response_mime_type="application/json",
                    ),
                )
                raw_txt = (response.text or "").strip()
                raw_txt = re.sub(r"^```json\s*", "", raw_txt)
                raw_txt = re.sub(r"\s*```$", "", raw_txt)
                parsed = json.loads(raw_txt)
                return parsed, model_name, ""
            except Exception as e:
                last_err = str(e)
                # При 404 (несъществуващ модел) веднага минаваме на следващия модел без чакане
                if "404" in last_err or "NOT_FOUND" in last_err:
                    break
                if attempt == 0:
                    time.sleep(2.5)

    return None, "", last_err


def match_items_with_gemini(client, items_with_candidates, rules_text, preferred_model):
    if not items_with_candidates:
        return {}

    prompt_lines = [
        "Ти си експерт по складова номенклатура на магазин/заведение в България.",
        "За всеки ред от фактура по-долу избери най-точния артикул от подадените кандидати от номенклатурата.",
        "",
        "ПРАВИЛА:",
        "1. Ако има специално правило в списъка по-долу, спази го задължително.",
        "2. Внимавай за разфасовката (мл, л, гр, кг) и вида опаковка (стъклена бутилка, кен, ПЕТ).",
        "3. Ако артикулът във фактурата е под-вариант (напр. 'Хайнекен Силвър 0.5 стъкло') и в кандидатите НЯМА такъв отделен вариант, избери базовия артикул от същата марка, вид опаковка и разфасовка (напр. 'Бира Хайнекен 500мл. Стъкло'). Ако в кандидатите ИМА точния вариант (напр. 'Ябълка' vs 'Слива'), избери точния.",
        "4. Върни JSON речник, където ключът е индексът на реда (като низ '0', '1', ...), а стойността е обект {'art_no': '...', 'name': '...'}. Ако няма подходящо съвпадение, върни празни низове.",
    ]
    if rules_text.strip():
        prompt_lines.append("")
        prompt_lines.append("СПЕЦИАЛНИ ПРАВИЛА ОТ ПОТРЕБИТЕЛЯ:")
        prompt_lines.append(rules_text.strip())

    prompt_lines.append("")
    prompt_lines.append("РЕДОВЕ ЗА СЪПОСТАВЯНЕ:")
    for idx, raw_name, cands in items_with_candidates:
        cand_str = "; ".join([f"[{c_art}] {c_name}" for c_art, c_name in cands])
        prompt_lines.append(f"Ред {idx}: '{raw_name}' -> Кандидати: {cand_str}")

    full_prompt = "\n".join(prompt_lines)
    models_to_try = discover_available_models(client, "gemini-2.5-flash")
    # Предпочитаме бърз модел за текстовото мачване, но ползваме и preferred_model като резерв
    if preferred_model not in models_to_try:
        models_to_try.append(preferred_model)

    for model_name in models_to_try:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=full_prompt,
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    response_mime_type="application/json",
                ),
            )
            txt = (resp.text or "").strip()
            txt = re.sub(r"^```json\s*", "", txt)
            txt = re.sub(r"\s*```$", "", txt)
            return json.loads(txt)
        except Exception:
            continue
    return {}


def detect_currency(parsed):
    cur = str(parsed.get("currency", "")).upper().strip()
    ev = str(parsed.get("currency_evidence", "")).lower()
    if any(k in ev for k in ["евро", "euro", "eur", "€", "ц."]):
        return "EUR"
    if any(k in ev for k in ["лева", "лв", "bgn"]):
        return "BGN"
    return cur if cur in ("EUR", "BGN") else "EUR"


def find_best_supplier(suppliers, sup_name, sup_eik):
    if not suppliers:
        return None
    clean_eik = re.sub(r"\D", "", str(sup_eik or ""))
    if clean_eik:
        for s in suppliers:
            s_tax = re.sub(r"\D", "", str(s.get("ContragentTaxNum", "") or s.get("ContragentVatNum", "")))
            if s_tax and (clean_eik == s_tax or clean_eik in s_tax or s_tax in clean_eik):
                return s

    norm_q = normalize_text(sup_name)
    if not norm_q:
        return None
    best_s = None
    best_score = 0.0
    for s in suppliers:
        s_name = normalize_text(s.get("ContragentName", ""))
        if not s_name:
            continue
        score = SequenceMatcher(None, norm_q, s_name).ratio()
        if score > best_score:
            best_score = score
            best_s = s
    return best_s if best_score >= 0.55 else None


# --- СТРАНИЧНО МЕНЮ ---
with st.sidebar:
    st.header("Настройки")
    api_key_input = st.text_input("Google Gemini API Key", value=get_secret("GEMINI_API_KEY"), type="password")

    selected_model = st.selectbox(
        "AI модел за четене на фактури",
        options=["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.0-flash"],
        index=0,
    )

    st.divider()
    st.subheader("1. Номенклатура")
    uploaded_nom = st.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])
    nom_df = load_nomenclature(uploaded_nom)
    if not nom_df.empty:
        st.info(f"Използва се локален nomenklatura.xls ({len(nom_df)} артикула)")
    else:
        st.warning("Няма заредена номенклатура.")

    st.divider()
    st.subheader("2. Специални правила (Памет)")
    current_rules = load_rules()
    edited_rules = st.text_area(
        "Правила за съответствия и изключения:",
        value=current_rules,
        height=130,
    )
    if st.button("Запиши правилата локално", use_container_width=True):
        save_rules_local(edited_rules)
        st.success("Правилата са записани локално!")

    if st.button("Запази промените в GitHub", use_container_width=True):
        save_rules_local(edited_rules)
        ok, msg = push_file_to_github("rules.txt", edited_rules, "Update rules.txt from app")
        if ok:
            st.success(msg)
        else:
            st.error(msg)

    if st.button("Изтегли обновения rules.txt", use_container_width=True):
        st.download_button(
            label="Свали rules.txt",
            data=edited_rules.encode("utf-8"),
            file_name="rules.txt",
            mime="text/plain",
            use_container_width=True,
        )

    st.divider()
    st.subheader("3. Връзка с I-CASH (Чернова)")
    icash_url = st.text_input("I-CASH API URL", value=get_secret("ICASH_API_URL", "https://v4.icash.bg/clientapi/v1"))
    icash_api_key = st.text_input("I-CASH API Key", value=get_secret("ICASH_API_KEY"), type="password")
    icash_secret_key = st.text_input("I-CASH Secret Key", value=get_secret("ICASH_SECRET_KEY"), type="password")
    icash_warehouse_id = st.text_input("Warehouse ID", value=get_secret("ICASH_WAREHOUSE_ID", "1"))
    icash_user_id = st.text_input("User ID", value=get_secret("ICASH_USER_ID", "2"))


# --- ОСНОВЕН ПАНЕЛ ---
st.title("Автоматичен импорт на фактури към I-CASH")

uploaded_files = st.file_uploader(
    "Качете снимки или PDF на фактури (може и няколко наведнъж)",
    type=["jpg", "jpeg", "png", "pdf"],
    accept_multiple_files=True,
)

if uploaded_files:
    if not api_key_input:
        st.error("Моля, въведете Google Gemini API Key в лявото меню или в Streamlit Secrets.")
        st.stop()

    client = genai.Client(api_key=api_key_input)
    memory_map = load_memory_map()

    # Свързване с I-CASH за списък с доставчици и обекти (кеширано в сесията)
    if "icash_suppliers" not in st.session_state:
        st.session_state["icash_suppliers"] = []
        st.session_state["icash_stores"] = {"1": "Обект 1"}
        st.session_state["icash_registers"] = [{"id": 1, "value": "Каса 1", "storeID": 1}]
        if icash_api_key and icash_secret_key:
            try:
                ic_tmp = ICashClient(icash_url, icash_api_key, icash_secret_key, icash_warehouse_id, icash_user_id)
                ok_login, login_data = ic_tmp.login()
                if ok_login:
                    st.session_state["icash_suppliers"] = ic_tmp.get_suppliers()
                    if isinstance(login_data, dict):
                        if login_data.get("stores"):
                            st.session_state["icash_stores"] = login_data["stores"]
                        if login_data.get("cashRegisters"):
                            st.session_state["icash_registers"] = login_data["cashRegisters"]
            except Exception:
                pass

    total_docs = len(uploaded_files)
    for doc_idx, up_file in enumerate(uploaded_files, start=1):
        file_hash = hashlib.md5(up_file.getvalue()).hexdigest()
        cache_key = f"parsed_{file_hash}_{selected_model}"

        if cache_key not in st.session_state:
            with st.spinner(f"Обработка на документ {doc_idx}/{total_docs}: {up_file.name}..."):
                part = prepare_file_part(up_file, max_size=2200)
                parsed, used_model, err_msg = extract_invoice_with_gemini(client, part, selected_model)
                if parsed is None:
                    st.error(
                        f"Временна грешка при връзка с Gemini API за {up_file.name}. "
                        f"Опитайте отново след няколко секунди или сменете модела от лявото меню.\n\n"
                        f"Детайли: {err_msg}"
                    )
                    continue

                # Подготовка на кандидати за мачване с номенклатурата
                to_match = []
                pre_matched = {}
                raw_items = parsed.get("items", [])
                for i, item in enumerate(raw_items):
                    r_name = str(item.get("raw_name", "")).strip()
                    norm_key = normalize_text(r_name)
                    if norm_key in memory_map:
                        pre_matched[str(i)] = memory_map[norm_key]
                    else:
                        cands = get_top_candidates(r_name, nom_df, top_k=15)
                        to_match.append((i, r_name, cands))

                ai_matched = match_items_with_gemini(client, to_match, edited_rules, used_model) if to_match else {}
                combined_match = {**ai_matched, **pre_matched}

                st.session_state[cache_key] = {
                    "parsed": parsed,
                    "used_model": used_model,
                    "matches": combined_match,
                }

        doc_state = st.session_state[cache_key]
        parsed = doc_state["parsed"]
        used_model = doc_state["used_model"]
        matches = doc_state["matches"]

        doc_num = str(parsed.get("doc_number", "")).strip()
        doc_date = str(parsed.get("doc_date", "")).strip()
        sup_name = str(parsed.get("supplier_name", "")).strip()
        sup_eik = str(parsed.get("supplier_eik", "")).strip()
        currency = detect_currency(parsed)
        invoice_subtotal = float(parsed.get("subtotal_no_vat") or 0.0)

        st.subheader(f"Документ {doc_idx}/{total_docs}: Фактура No {doc_num} ({up_file.name})")
        st.caption(f"Валута: {currency} | Модел: {used_model} | Разпознат доставчик: {sup_name} | ЕИК: {sup_eik}")

        # --- БЪРЗО ОБУЧЕНИЕ В НОМЕНКЛАТУРАТА ---
        raw_items = parsed.get("items", [])
        if raw_items and not nom_df.empty:
            with st.expander("Бързо обучение в номенклатурата и запаметяване занапред:", expanded=False):
                c1, c2, c3 = st.columns([3, 3, 1.5])
                with c1:
                    row_options = [f"Ред {idx + 1}: {it.get('raw_name', '')}" for idx, it in enumerate(raw_items)]
                    sel_row_label = st.selectbox("1. Избери ред от фактурата", row_options, key=f"teach_row_{cache_key}")
                    sel_row_idx = row_options.index(sel_row_label)
                with c2:
                    nom_options = [f"{r['art_no']} - {r['name']}" for _, r in nom_df.iterrows()]
                    sel_nom_label = st.selectbox("2. Търси по име или Арт No", nom_options, key=f"teach_nom_{cache_key}")
                with c3:
                    st.write("")
                    st.write("")
                    if st.button("Приложи и запомни", key=f"teach_btn_{cache_key}", use_container_width=True):
                        chosen_art, chosen_name = sel_nom_label.split(" - ", 1)
                        raw_target_name = str(raw_items[sel_row_idx].get("raw_name", "")).strip()
                        memory_map[normalize_text(raw_target_name)] = {
                            "art_no": chosen_art.strip(),
                            "name": chosen_name.strip(),
                        }
                        save_memory_map(memory_map)
                        st.session_state[cache_key]["matches"][str(sel_row_idx)] = {
                            "art_no": chosen_art.strip(),
                            "name": chosen_name.strip(),
                        }
                        st.rerun()

        # --- ПОСТРОЯВАНЕ НА ТАБЛИЦАТА С РЕДОВЕ ---
        rows_data = []
        for idx, item in enumerate(raw_items):
            r_name = str(item.get("raw_name", "")).strip()
            raw_qty = float(item.get("raw_qty") or 0.0)
            unit_no_vat = float(item.get("unit_price_no_vat") or 0.0)
            net_total = float(item.get("net_line_total") or 0.0)
            vat_rate = float(item.get("vat_rate") or 20.0)

            # Корекция ако моделът е разменил единична цена и обща стойност на реда
            if raw_qty > 1 and unit_no_vat > 0 and net_total > 0:
                if abs(raw_qty * unit_no_vat - net_total) > 0.05 and abs(unit_no_vat - net_total) < 0.02:
                    unit_no_vat = round(net_total / raw_qty, 5)

            # Чисто Python преизчисляване на групови опаковки (КУТИЯ / ЧУВАЛ / КАШОН / ДИСПЛЕЙ)
            mult = extract_bulk_pack_multiplier(r_name, raw_qty, unit_no_vat)
            final_qty = round(raw_qty * mult, 3)
            final_price_no_vat = round(unit_no_vat / float(mult), 5) if mult > 1 else round(unit_no_vat, 5)
            final_price_with_vat = round(final_price_no_vat * (1.0 + vat_rate / 100.0), 4)

            m_info = matches.get(str(idx), {})
            art_no = str(m_info.get("art_no", "")).strip()
            art_name = str(m_info.get("name", "")).strip()

            rows_data.append({
                "Артикул": art_name,
                "Kоличество": final_qty,
                "Доставна цена с ДДС": final_price_with_vat,
                "Доставна цена без ДДС": final_price_no_vat,
                "Артикулен номер": art_no,
                "_Проверка (Фактура -> Номенклатура)": r_name,
            })

        df_table = pd.DataFrame(rows_data)
        edited_df = st.data_editor(
            df_table,
            num_rows="dynamic",
            use_container_width=True,
            key=f"editor_{cache_key}",
        )

        # --- СЧЕТОВОДЕН СВЕТОФАР ЗА ПРОВЕРКА НА ДАНЪЧНАТА ОСНОВА ---
        calc_subtotal = 0.0
        for _, er in edited_df.iterrows():
            q_val = float(er.get("Kоличество") or 0.0)
            p_val = float(er.get("Доставна цена без ДДС") or 0.0)
            calc_subtotal += q_val * p_val
        calc_subtotal = round(calc_subtotal, 2)

        if invoice_subtotal > 0:
            diff = round(calc_subtotal - invoice_subtotal, 2)
            if abs(diff) <= 0.03:
                st.success(
                    f"Счетоводна проверка: Сборът без ДДС ({calc_subtotal:.2f} {currency}) съвпада 100% с данъчната основа на фактурата ({invoice_subtotal:.2f} {currency})."
                )
            else:
                sign = "+" if diff > 0 else ""
                st.error(
                    f"Счетоводна проверка: Има разлика от {sign}{diff:.2f} {currency}! "
                    f"Сбор от таблицата: {calc_subtotal:.2f} {currency} | Данъчна основа по фактурата: {invoice_subtotal:.2f} {currency}."
                )

        # --- ЕКСПОРТ КЪМ EXCEL И ДИРЕКТЕН ЗАПИС В I-CASH ---
        col_exp, col_icash = st.columns([1.2, 2.5])
        with col_exp:
            out_buf = io.BytesIO()
            export_cols = ["Артикул", "Kоличество", "Доставна цена с ДДС", "Доставна цена без ДДС", "Артикулен номер"]
            edited_df[export_cols].to_excel(out_buf, index=False)
            st.download_button(
                label=f"Изтегли Import_{doc_num or doc_idx}.xlsx",
                data=out_buf.getvalue(),
                file_name=f"Import_{doc_num or doc_idx}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"dl_{cache_key}",
                use_container_width=True,
            )

        with col_icash:
            if icash_api_key and icash_secret_key:
                suppliers = st.session_state.get("icash_suppliers", [])
                matched_sup = find_best_supplier(suppliers, sup_name, sup_eik)
                sup_options = ["(Без избран доставчик)"] + [
                    f"{s.get('ContragentID')} - {s.get('ContragentName')} (ЕИК: {s.get('ContragentTaxNum', '')})"
                    for s in suppliers
                ]
                default_sup_idx = 0
                if matched_sup:
                    target_prefix = f"{matched_sup.get('ContragentID')} - "
                    for s_i, opt in enumerate(sup_options):
                        if opt.startswith(target_prefix):
                            default_sup_idx = s_i
                            break

                ic1, ic2, ic3 = st.columns([2, 1.5, 1.2])
                with ic1:
                    chosen_sup_str = st.selectbox(
                        "Доставчик в I-CASH",
                        options=sup_options,
                        index=default_sup_idx,
                        key=f"sup_{cache_key}",
                    )
                with ic2:
                    stores_map = st.session_state.get("icash_stores", {"1": "Обект 1"})
                    store_keys = list(stores_map.keys())
                    chosen_store = st.selectbox(
                        "Склад / Обект",
                        options=store_keys,
                        format_func=lambda k: f"{k} - {stores_map[k]}",
                        key=f"store_{cache_key}",
                    )
                with ic3:
                    st.write("")
                    st.write("")
                    if st.button("Изпрати в I-CASH", key=f"send_icash_{cache_key}", type="primary", use_container_width=True):
                        contragent_id = None
                        if chosen_sup_str != "(Без избран доставчик)":
                            contragent_id = int(chosen_sup_str.split(" - ", 1)[0])

                        regs = st.session_state.get("icash_registers", [])
                        reg_id = 1
                        for rg in regs:
                            if str(rg.get("storeID")) == str(chosen_store):
                                reg_id = int(rg.get("id", 1))
                                break
                        if regs and reg_id == 1:
                            reg_id = int(regs[0].get("id", 1))

                        ic_client = ICashClient(icash_url, icash_api_key, icash_secret_key, icash_warehouse_id, icash_user_id)
                        ok_l, msg_l = ic_client.login()
                        if not ok_l:
                            st.error(f"Грешка при вход в I-CASH: {msg_l}")
                        else:
                            ok_d, res_d = ic_client.create_draft_delivery(
                                store_id=chosen_store,
                                cash_register_id=reg_id,
                                contragent_id=contragent_id,
                                doc_number=doc_num,
                                rows=edited_df.to_dict(orient="records"),
                            )
                            if ok_d:
                                st.success(
                                    f"Черновата е записана в I-CASH! Операция № {res_d['OperationID']} | "
                                    f"Добавени редове: {res_d['added_count']}"
                                )
                                if res_d.get("skipped"):
                                    st.warning("Пропуснати редове: " + "; ".join(res_d["skipped"]))
                            else:
                                st.error(str(res_d))

        st.divider()
