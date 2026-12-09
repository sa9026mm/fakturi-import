import io
import json
import os
import re
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

import pandas as pd
import requests
import streamlit as st
from google import genai
from google.genai import types
from PIL import Image

try:
    from icash_api import ICashClient
except Exception:
    ICashClient = None

st.set_page_config(page_title="Автоматичен импорт на фактури към I-CASH", layout="wide")

APP_DIR = Path(__file__).resolve().parent
RULES_FILE = APP_DIR / "rules.txt"
LEARNED_FILE = APP_DIR / "learned_matches.json"
DEFAULT_NOM_CANDIDATES = [
    APP_DIR / "nomenklatura.xls",
    APP_DIR / "nomenklatura.xlsx",
    APP_DIR / "nomenklatura.csv",
]

CYR_TO_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n",
    "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
    "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sht", "ъ": "a", "ь": "y",
    "ю": "yu", "я": "ya",
}


def transliterate_bg(text: str) -> str:
    res = []
    for ch in text.lower():
        res.append(CYR_TO_LAT.get(ch, ch))
    return "".join(res)


def normalize_text(text: str) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).lower()
    s = re.sub(r"[/\\]+\s*[xх]\s*\d+\s*[/\\]*", " ", s)
    s = re.sub(r"\b(кр|кратно)\s*на\s*\d+\b", " ", s)
    s = re.sub(r"(\d+[.,]?\d*)\s*(л|l)\b", lambda m: f" {int(round(float(m.group(1).replace(',', '.')) * 1000))}ml ", s)
    s = re.sub(r"(\d+[.,]?\d*)\s*(мл|ml)\b", lambda m: f" {int(round(float(m.group(1).replace(',', '.'))))}ml ", s)
    s = re.sub(r"(\d+[.,]?\d*)\s*(кг|kg)\b", lambda m: f" {int(round(float(m.group(1).replace(',', '.')) * 1000))}g ", s)
    s = re.sub(r"(\d+[.,]?\d*)\s*(гр|g)\b", lambda m: f" {int(round(float(m.group(1).replace(',', '.'))))}g ", s)
    s = re.sub(r"[^a-zа-я0-9]+", " ", s)
    return " ".join(s.split())


def extract_size_tokens(norm_str: str) -> set:
    return set(re.findall(r"\b\d+(?:ml|g)\b", norm_str))


def extract_bulk_pack_multiplier(raw_name: str, raw_unit: str, raw_qty: float, unit_price_no_vat: float) -> int:
    name_u = str(raw_name or "").upper()
    unit_u = str(raw_unit or "").upper()

    m = re.search(r"[/\\]\s*(\d{1,3})\s*БР\.?\s*(КУТИЯ|КУТ|ЧУВАЛ|ДИСПЛЕЙ|КАШОН|ПАКЕТ)\b", name_u)
    if not m:
        m = re.search(r"(\d{1,3})\s*БР\.?\s*(?:В\s*)?(КУТИЯ|КУТ|ЧУВАЛ|ДИСПЛЕЙ|КАШОН)\b", name_u)
    if not m:
        return 1

    mult = int(m.group(1))
    if mult <= 1 or mult > 200:
        return 1

    is_bulk_unit = any(k in unit_u for k in ["КУТ", "ЧУВ", "КАШ", "СТЕК", "ДИСП", "ПАК"])
    if is_bulk_unit:
        return mult

    if raw_qty <= 10 and (unit_price_no_vat / mult) >= 0.03:
        return mult

    return 1


def load_rules() -> str:
    if RULES_FILE.exists():
        return RULES_FILE.read_text(encoding="utf-8")
    return ""


def save_rules(text: str):
    RULES_FILE.write_text(text, encoding="utf-8")


def load_learned() -> dict:
    if LEARNED_FILE.exists():
        try:
            return json.loads(LEARNED_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_learned(data: dict):
    LEARNED_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def push_file_to_github(file_path: Path, commit_msg: str) -> tuple[bool, str]:
    token = st.secrets.get("GITHUB_TOKEN", "")
    repo = st.secrets.get("GITHUB_REPO", "")
    branch = st.secrets.get("GITHUB_BRANCH", "main")
    if not token or not repo:
        return False, "Липсват GITHUB_TOKEN или GITHUB_REPO в Streamlit Secrets."
    import base64
    rel_path = file_path.name
    url = f"https://api.github.com/repos/{repo}/contents/{rel_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    sha = None
    get_resp = requests.get(url, headers=headers, params={"ref": branch}, timeout=15)
    if get_resp.status_code == 200:
        sha = get_resp.json().get("sha")
    content_b64 = base64.b64encode(file_path.read_bytes()).decode("utf-8")
    payload = {
        "message": commit_msg,
        "content": content_b64,
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha
    put_resp = requests.put(url, headers=headers, json=payload, timeout=20)
    if put_resp.status_code in (200, 201):
        return True, "Записано успешно в GitHub."
    return False, f"GitHub грешка ({put_resp.status_code}): {put_resp.text}"


def read_nomenclature_df(file_obj_or_path) -> pd.DataFrame:
    name = getattr(file_obj_or_path, "name", str(file_obj_or_path)).lower()
    if name.endswith(".csv"):
        for enc in ("utf-8", "cp1251", "latin1"):
            try:
                if hasattr(file_obj_or_path, "seek"):
                    file_obj_or_path.seek(0)
                df = pd.read_csv(file_obj_or_path, encoding=enc, sep=None, engine="python")
                if len(df.columns) >= 2:
                    break
            except Exception:
                df = None
    else:
        if hasattr(file_obj_or_path, "seek"):
            file_obj_or_path.seek(0)
        try:
            df = pd.read_excel(file_obj_or_path)
        except Exception:
            if hasattr(file_obj_or_path, "seek"):
                file_obj_or_path.seek(0)
            tables = pd.read_html(file_obj_or_path)
            df = tables[0]

    if df is None or df.empty:
        raise ValueError("Празен или невалиден файл с номенклатура.")

    df.columns = [str(c).strip() for c in df.columns]
    code_col = None
    name_col = None
    for c in df.columns:
        cl = c.lower()
        if code_col is None and any(k in cl for k in ["артикулен номер", "арт", "код", "инв", "номер", "id", "code"]):
            code_col = c
        if name_col is None and any(k in cl for k in ["наименование", "артикул", "име", "стока", "name", "item"]):
            if c != code_col:
                name_col = c

    if code_col is None:
        code_col = df.columns[0]
    if name_col is None:
        name_col = df.columns[1] if len(df.columns) > 1 else df.columns[0]

    out = pd.DataFrame()
    out["code"] = df[code_col].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    out["name"] = df[name_col].astype(str).str.strip()
    out = out[(out["code"] != "") & (out["code"] != "nan") & (out["name"] != "") & (out["name"] != "nan")].copy()
    out["norm"] = out["name"].apply(normalize_text)
    out["translit"] = out["norm"].apply(transliterate_bg)
    out["tokens"] = out["norm"].apply(lambda x: set(x.split()))
    out["translit_tokens"] = out["translit"].apply(lambda x: set(x.split()))
    out["sizes"] = out["norm"].apply(extract_size_tokens)
    return out.reset_index(drop=True)


def get_top_candidates(raw_name: str, nom_df: pd.DataFrame, top_k: int = 25) -> list[dict]:
    q_norm = normalize_text(raw_name)
    q_trans = transliterate_bg(q_norm)
    q_tokens = {t for t in q_norm.split() if len(t) >= 2}
    q_ttokens = {t for t in q_trans.split() if len(t) >= 2}
    q_sizes = extract_size_tokens(q_norm)

    scored = []
    for idx, row in nom_df.iterrows():
        c_tokens = row["tokens"]
        c_ttokens = row["translit_tokens"]
        c_sizes = row["sizes"]

        overlap = len(q_tokens & c_tokens)
        toverlap = len(q_ttokens & c_ttokens)
        best_ov = max(overlap, toverlap)

        ratio = max(
            SequenceMatcher(None, q_norm, row["norm"]).ratio(),
            SequenceMatcher(None, q_trans, row["translit"]).ratio(),
        )
        size_bonus = 0.0
        if q_sizes and c_sizes:
            if q_sizes == c_sizes:
                size_bonus = 0.35
            else:
                size_bonus = -0.35

        score = best_ov * 0.45 + ratio + size_bonus
        if score > 0.25:
            scored.append((score, idx))

    scored.sort(key=lambda x: x[0], reverse=True)
    results = []
    for _, idx in scored[:top_k]:
        r = nom_df.iloc[idx]
        results.append({"code": r["code"], "name": r["name"]})
    return results


def prepare_part(uploaded_file, max_size: int = 2200):
    raw_bytes = uploaded_file.getvalue()
    mime = uploaded_file.type or ""
    fname = uploaded_file.name.lower()
    if fname.endswith(".pdf") or "pdf" in mime:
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


def extract_json_block(text: str) -> dict:
    if not text:
        raise ValueError("Празен отговор от модела.")
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start:end + 1]
    return json.loads(cleaned)


def discover_available_models(client) -> list[str]:
    try:
        names = []
        for m in client.models.list():
            mname = getattr(m, "name", "") or ""
            if mname.startswith("models/"):
                mname = mname[len("models/"):]
            if "gemini" in mname and not any(bad in mname for bad in ["embedding", "imagen", "veo", "aqa", "tts", "audio"]):
                names.append(mname)
        return names
    except Exception:
        return []


def build_model_chain(client, preferred_model: str) -> list[str]:
    base_order = [
        preferred_model,
        "gemini-3.1-pro-preview",
        "gemini-3.1-flash-lite-preview",
        "gemini-2.5-flash-lite",
    ]
    available = discover_available_models(client)
    chain = []
    for m in base_order:
        if m and m not in chain:
            if not available or m in available:
                chain.append(m)
    if available:
        for m in available:
            if m not in chain and ("3.1" in m or "2.5-flash-lite" in m or "flash" in m):
                chain.append(m)
    return chain or ["gemini-3.1-pro-preview", "gemini-2.5-flash-lite"]


def generate_with_fallback(client, contents, preferred_model: str) -> tuple[str, str]:
    chain = build_model_chain(client, preferred_model)
    last_err = None
    for model_name in chain:
        for attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(temperature=0.0),
                )
                if resp and resp.text:
                    return resp.text, model_name
            except Exception as e:
                last_err = e
                err_str = str(e)
                if any(code in err_str for code in ["404", "NOT_FOUND", "no longer available", "400", "INVALID_ARGUMENT"]):
                    break
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(str(last_err))


def detect_currency(parsed: dict) -> str:
    ev = f"{parsed.get('currency', '')} {parsed.get('currency_evidence', '')}".lower()
    if any(k in ev for k in ["eur", "евро", "euro", "ц."]):
        return "EUR"
    if any(k in ev for k in ["bgn", "лв", "лева"]):
        return "BGN"
    return "EUR"


def extract_invoice_with_gemini(client, part, preferred_model: str) -> tuple[dict, str]:
    prompt = """Ти си прецизен счетоводен OCR асистент за български фактури.
Прочети таблицата със стоки от документа ред по ред и върни САМО валиден JSON обект без допълнителен текст.

КРИТИЧНИ ПРАВИЛА ПРИ ЧЕТЕНЕ НА ТАБЛИЦАТА:
1. Чети ВСЕКИ ред строго хоризонтално по неговата собствена линия.
2. НИКОГА не прехвърляй количество, единична цена или стойност от долен или горен ред върху празни клетки. Ако на даден ред колоните Ед. цена и Стойност са празни (промоция/бонус), запиши unit_price_no_vat: 0.0 и net_line_total: 0.0, а запази точното количество на този ред.
3. Запиши буквално количеството (qty), мерната единица (unit), единичната цена без ДДС (unit_price_no_vat) и общата стойност без ДДС (net_line_total) точно както са отпечатани на реда, БЕЗ да ги умножаваш или делиш.
4. Прочети от долната част на фактурата общата Данъчна основа (subtotal_no_vat), общото ДДС (vat_total), общата сума за плащане (grand_total) и текста на реда „Словом“ в currency_evidence.
5. Не включвай редове за амбалаж/каси освен ако не са реална стока, или ги отбележи точно както са написани.

Формат на JSON:
{
  "supplier_name": "име на доставчика",
  "supplier_eik": "9 или 10 цифри ЕИК без BG",
  "doc_number": "номер на фактурата",
  "doc_date": "DD.MM.YYYY",
  "currency": "EUR или BGN",
  "currency_evidence": "текст от Словом или валутен знак",
  "subtotal_no_vat": 0.0,
  "vat_total": 0.0,
  "grand_total": 0.0,
  "items": [
    {
      "row_no": 1,
      "raw_name": "точното наименование от реда",
      "unit": "бр. / кутия / чувал",
      "qty": 0.0,
      "vat_rate": 20.0,
      "unit_price_no_vat": 0.0,
      "net_line_total": 0.0
    }
  ]
}"""
    raw_text, used_model = generate_with_fallback(client, [part, prompt], preferred_model)
    parsed = extract_json_block(raw_text)
    return parsed, used_model


def match_items_with_nomenclature(
    client,
    items: list[dict],
    nom_df: pd.DataFrame,
    rules_text: str,
    learned_map: dict,
    preferred_model: str,
) -> list[dict]:
    results = [None] * len(items)
    nom_by_code = dict(zip(nom_df["code"], nom_df["name"]))

    to_query = []
    for idx, it in enumerate(items):
        raw_name = str(it.get("raw_name", "")).strip()
        norm_key = normalize_text(raw_name)
        if raw_name in learned_map and str(learned_map[raw_name]) in nom_by_code:
            code = str(learned_map[raw_name])
            results[idx] = {"code": code, "name": nom_by_code[code]}
            continue
        if norm_key in learned_map and str(learned_map[norm_key]) in nom_by_code:
            code = str(learned_map[norm_key])
            results[idx] = {"code": code, "name": nom_by_code[code]}
            continue

        cands = get_top_candidates(raw_name, nom_df, top_k=25)
        to_query.append({
            "idx": idx,
            "raw_name": raw_name,
            "candidates": cands,
        })

    if not to_query:
        return results

    prompt = f"""Ти си експерт по стокова номенклатура в български магазин/заведение.
За всеки ред от фактурата избери НАЙ-ТОЧНИЯ съответстващ артикул от предоставения списък с кандидати от номенклатурата.

СПЕЦИАЛНИ ПРАВИЛА ОТ ПОТРЕБИТЕЛЯ (ЗАДЪЛЖИТЕЛНИ):
{rules_text if rules_text.strip() else "Няма допълнителни правила."}

СТРОГИ ПРАВИЛА ЗА СЪПОСТАВЯНЕ:
1. НИКОГА не заменяй една марка с друга (напр. ПЛАТИНУМ не е Финландия; РЕД БУЛ не е Монстър; ШАРДОНЕ не е Мавруд; КАМЕНИЦА не е Шуменско).
2. Разфасовката (мл/л/гр/кг) и видът опаковка (кен, стъкло, ПВЦ) трябва да съвпадат.
3. Ако във фактурата има под-вариант (напр. „СИЛВЪР ХАЙНЕКЕН 0.5 Л. СТЪКЛО“) и в кандидатите НЯМА отделен артикул за „Силвър“, избери базовия артикул от същата марка, разфасовка и опаковка („Бира Хайнекен 500мл. Стъкло“).
4. Ако в кандидатите няма подходящ артикул от същата марка, върни празен string "" за code.

Върни САМО валиден JSON в следния формат:
{{
  "matches": [
    {{"idx": 0, "code": "артикулен номер от кандидатите или празно"}}
  ]
}}

ДАННИ ЗА СЪПОСТАВЯНЕ:
{json.dumps(to_query, ensure_ascii=False)}"""

    try:
        raw_text, _ = generate_with_fallback(client, [prompt], preferred_model)
        parsed = extract_json_block(raw_text)
        for m in parsed.get("matches", []):
            i = int(m.get("idx", -1))
            code = str(m.get("code", "")).strip()
            if 0 <= i < len(results):
                if code and code in nom_by_code:
                    results[i] = {"code": code, "name": nom_by_code[code]}
                else:
                    results[i] = {"code": "", "name": ""}
    except Exception:
        for q in to_query:
            i = q["idx"]
            if results[i] is None:
                results[i] = {"code": "", "name": ""}

    for i in range(len(results)):
        if results[i] is None:
            results[i] = {"code": "", "name": ""}
    return results


def find_best_supplier(suppliers: list[dict], eik: str, name: str):
    clean_eik = re.sub(r"\D", "", str(eik or ""))
    if clean_eik:
        for s in suppliers:
            s_eik = re.sub(r"\D", "", str(s.get("ContragentTaxNum", "") or s.get("ContragentVatNum", "")))
            if s_eik and clean_eik in s_eik:
                return s
    norm_n = normalize_text(name)
    best_s = None
    best_r = 0.0
    for s in suppliers:
        sn = normalize_text(s.get("ContragentName", ""))
        if not sn:
            continue
        r = SequenceMatcher(None, norm_n, sn).ratio()
        if r > best_r:
            best_r = r
            best_s = s
    return best_s if best_r >= 0.55 else None


st.sidebar.header("Настройки")
api_key = st.secrets.get("GEMINI_API_KEY", "")
if not api_key:
    api_key = st.sidebar.text_input("Google Gemini API Key", type="password")
else:
    st.sidebar.text_input("Google Gemini API Key", value="••••••••••••••••••••", type="password", disabled=True)

selected_model = st.sidebar.selectbox(
    "AI модел за четене на фактури",
    options=[
        "gemini-3.1-pro-preview",
        "gemini-3.1-flash-lite-preview",
        "gemini-2.5-flash-lite",
    ],
    index=0,
)

st.sidebar.divider()
st.sidebar.subheader("1. Номенклатура")
uploaded_nom = st.sidebar.file_uploader("Качете актуална номенклатура (CSV, XLS или XLSX)", type=["csv", "xls", "xlsx"])

nom_df = None
nom_source_label = ""
if uploaded_nom is not None:
    try:
        nom_df = read_nomenclature_df(uploaded_nom)
        nom_source_label = f"Качен файл: {uploaded_nom.name} ({len(nom_df)} артикула)"
    except Exception as e:
        st.sidebar.error(f"Грешка при четене на номенклатура: {e}")
else:
    for cand in DEFAULT_NOM_CANDIDATES:
        if cand.exists():
            try:
                nom_df = read_nomenclature_df(cand)
                nom_source_label = f"Използва се локален {cand.name} ({len(nom_df)} артикула)"
                break
            except Exception as e:
                st.sidebar.error(f"Грешка в {cand.name}: {e}")

if nom_source_label:
    st.sidebar.info(nom_source_label)

st.sidebar.divider()
st.sidebar.subheader("2. Специални правила (Памет)")
current_rules = load_rules()
edited_rules = st.sidebar.text_area(
    "Правила за съответствия и изключения:",
    value=current_rules,
    height=130,
)
if st.sidebar.button("Запиши правилата локално", use_container_width=True):
    save_rules(edited_rules)
    st.sidebar.success("Правилата са запазени.")

if st.sidebar.button("Запази промените в GitHub", use_container_width=True):
    save_rules(edited_rules)
    ok1, msg1 = push_file_to_github(RULES_FILE, "Update rules.txt")
    if LEARNED_FILE.exists():
        push_file_to_github(LEARNED_FILE, "Update learned_matches.json")
    if ok1:
        st.sidebar.success(msg1)
    else:
        st.sidebar.warning(msg1)

st.sidebar.divider()
st.sidebar.subheader("3. Връзка с I-CASH (Чернова)")
icash_url = st.secrets.get("ICASH_URL", "https://v4.icash.bg/clientapi/v1")
icash_api_key = st.secrets.get("ICASH_API_KEY", "")
icash_secret_key = st.secrets.get("ICASH_SECRET_KEY", "")
icash_warehouse_id = st.secrets.get("ICASH_WAREHOUSE_ID", "")
icash_user_id = st.secrets.get("ICASH_USER_ID", "2")

st.title("Автоматичен импорт на фактури към I-CASH")

if not api_key:
    st.warning("Моля, въведете Google Gemini API Key в лявото меню или в Streamlit Secrets.")
    st.stop()

if nom_df is None:
    st.warning("Моля, качете файл с номенклатура в лявото меню.")
    st.stop()

uploaded_files = st.file_uploader(
    "Качете снимки или PDF на фактури (може и няколко наведнъж)",
    type=["jpg", "jpeg", "png", "webp", "pdf"],
    accept_multiple_files=True,
)

if not uploaded_files:
    st.stop()

client = genai.Client(api_key=api_key)
learned_map = load_learned()

if "invoice_cache" not in st.session_state:
    st.session_state["invoice_cache"] = {}

for f_idx, up_file in enumerate(uploaded_files, start=1):
    file_sig = f"{up_file.name}_{up_file.size}_{selected_model}"
    if file_sig not in st.session_state["invoice_cache"]:
        with st.spinner(f"Обработка на {up_file.name} с {selected_model}..."):
            try:
                part = prepare_part(up_file, max_size=2200)
                parsed, used_model = extract_invoice_with_gemini(client, part, selected_model)
                matched = match_items_with_nomenclature(
                    client,
                    parsed.get("items", []),
                    nom_df,
                    edited_rules,
                    learned_map,
                    selected_model,
                )
                st.session_state["invoice_cache"][file_sig] = {
                    "parsed": parsed,
                    "used_model": used_model,
                    "matched": matched,
                }
            except Exception as e:
                st.error(f"Грешка при обработка на {up_file.name}: {e}")
                continue

    cached = st.session_state["invoice_cache"][file_sig]
    parsed = cached["parsed"]
    used_model = cached["used_model"]
    matched = cached["matched"]

    currency = detect_currency(parsed)
    doc_num = str(parsed.get("doc_number", "")).strip()
    doc_date = str(parsed.get("doc_date", "")).strip()
    sup_name = str(parsed.get("supplier_name", "")).strip()
    sup_eik = str(parsed.get("supplier_eik", "")).strip()
    subtotal_invoice = float(parsed.get("subtotal_no_vat") or 0.0)

    st.subheader(f"Документ {f_idx}/{len(uploaded_files)}: Фактура No {doc_num} ({up_file.name})")
    st.caption(f"Валута: {currency} | Модел: {used_model} | Разпознат доставчик: {sup_name} | ЕИК: {sup_eik}")

    raw_items = parsed.get("items", [])

    # Бързо търсене и обучение
    with st.expander("Бързо търсене в номенклатурата и запаметяване занапред", expanded=True):
        c1, c2, c3 = st.columns([2, 2, 1])
        row_labels = [f"Ред {i+1}: {it.get('raw_name', '')}" for i, it in enumerate(raw_items)]
        selected_row_label = c1.selectbox(
            "1. Избери ред от фактурата",
            options=row_labels,
            key=f"sel_row_{file_sig}",
        )
        sel_idx = row_labels.index(selected_row_label) if selected_row_label in row_labels else 0
        search_q = c2.text_input(
            "2. Търси по име или Арт No",
            placeholder="Напиши част от име или номер...",
            key=f"search_q_{file_sig}",
        )
        if search_q.strip():
            sq = search_q.strip().lower()
            filtered_nom = nom_df[
                nom_df["code"].str.lower().str.contains(sq, regex=False)
                | nom_df["name"].str.lower().str.contains(sq, regex=False)
            ].head(40)
        else:
            cands_preview = get_top_candidates(raw_items[sel_idx].get("raw_name", ""), nom_df, top_k=20)
            cand_codes = [c["code"] for c in cands_preview]
            filtered_nom = nom_df[nom_df["code"].isin(cand_codes)]

        nom_options = [f"{r['code']} - {r['name']}" for _, r in filtered_nom.iterrows()]
        chosen_nom_opt = c2.selectbox(
            "Резултати от номенклатурата",
            options=nom_options if nom_options else ["Няма намерени резултати"],
            key=f"nom_res_{file_sig}",
        )
        if c3.button("Приложи и запомни", key=f"apply_learn_{file_sig}", use_container_width=True):
            if " - " in chosen_nom_opt:
                chosen_code, chosen_name = chosen_nom_opt.split(" - ", 1)
                raw_target = str(raw_items[sel_idx].get("raw_name", "")).strip()
                learned_map[raw_target] = chosen_code.strip()
                learned_map[normalize_text(raw_target)] = chosen_code.strip()
                save_learned(learned_map)
                cached["matched"][sel_idx] = {"code": chosen_code.strip(), "name": chosen_name.strip()}
                st.rerun()

    # Сглобяване на таблицата
    table_rows = []
    for idx, it in enumerate(raw_items):
        raw_name = str(it.get("raw_name", "")).strip()
        raw_unit = str(it.get("unit", "")).strip()
        raw_qty = float(it.get("qty") or 0.0)
        vat_rate = float(it.get("vat_rate") if it.get("vat_rate") is not None else 20.0)
        unit_no_vat = float(it.get("unit_price_no_vat") or 0.0)
        net_total = float(it.get("net_line_total") or 0.0)

        if unit_no_vat == 0.0 and net_total > 0.0 and raw_qty > 0.0:
            unit_no_vat = net_total / raw_qty

        mult = extract_bulk_pack_multiplier(raw_name, raw_unit, raw_qty, unit_no_vat)
        final_qty = round(raw_qty * mult, 3)
        final_unit_no_vat = round(unit_no_vat / mult, 5) if mult > 1 else round(unit_no_vat, 5)
        final_unit_with_vat = round(final_unit_no_vat * (1.0 + vat_rate / 100.0), 4)

        m_info = matched[idx] if idx < len(matched) else {"code": "", "name": ""}
        table_rows.append({
            "Артикул": m_info.get("name", ""),
            "Kоличество": final_qty,
            "Доставна цена с ДДС": final_unit_with_vat,
            "Доставна цена без ДДС": final_unit_no_vat,
            "Артикулен номер": m_info.get("code", ""),
            "_Проверка (Фактура -> Номенклатура)": raw_name,
        })

    df_view = pd.DataFrame(table_rows)
    df_view.index = range(1, len(df_view) + 1)

    table_height = (len(df_view) + 1) * 35 + 15
    edited_df = st.data_editor(
        df_view,
        use_container_width=True,
        height=table_height,
        num_rows="dynamic",
        key=f"editor_{file_sig}",
    )

    # Счетоводна проверка
    calc_subtotal = float((edited_df["Kоличество"].fillna(0) * edited_df["Доставна цена без ДДС"].fillna(0)).sum())
    diff = round(calc_subtotal - subtotal_invoice, 2)
    if subtotal_invoice > 0:
        if abs(diff) <= 0.02:
            st.success(f"Счетоводна проверка: Сумата съвпада! Сбор от таблицата: {calc_subtotal:.2f} {currency} | Данъчна основа по фактура: {subtotal_invoice:.2f} {currency}")
        else:
            sign = "+" if diff > 0 else ""
            st.error(f"Счетоводна проверка: Има разлика от {sign}{diff:.2f} {currency}! Сбор от таблицата: {calc_subtotal:.2f} {currency} | Данъчна основа по фактура: {subtotal_invoice:.2f} {currency}")

    # Експорт към Excel
    export_cols = ["Артикул", "Kоличество", "Доставна цена с ДДС", "Доставна цена без ДДС", "Артикулен номер"]
    export_df = edited_df[export_cols].copy()
    excel_buf = io.BytesIO()
    with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
        export_df.to_excel(writer, index=False, sheet_name="Import")

    col_dl, col_icash = st.columns([1, 2])
    col_dl.download_button(
        label=f"Изтегли Import_{doc_num or f_idx}.xlsx",
        data=excel_buf.getvalue(),
        file_name=f"Import_{doc_num or f_idx}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"dl_{file_sig}",
    )

    # Изпращане към I-CASH
    if ICashClient and icash_api_key and icash_secret_key and icash_warehouse_id:
        with col_icash.expander("Изпрати като чернова в I-CASH", expanded=False):
            ic = ICashClient(icash_url, icash_api_key, icash_secret_key, icash_warehouse_id, icash_user_id)
            ok_login, login_data = ic.login()
            if ok_login:
                stores = login_data.get("stores", {})
                registers = login_data.get("cashRegisters", [])
                store_opts = {f"{k} - {v}": int(k) for k, v in stores.items()} if isinstance(stores, dict) else {"1 - Основен склад": 1}
                reg_opts = {f"{r['id']} - {r['value']}": int(r["id"]) for r in registers} if registers else {"1 - Каса 1": 1}

                suppliers = ic.get_suppliers()
                best_sup = find_best_supplier(suppliers, sup_eik, sup_name)
                sup_opts = {"0 - Без избран доставчик": 0}
                default_sup_idx = 0
                for s_i, s in enumerate(suppliers, start=1):
                    label = f"{s.get('ContragentID')} - {s.get('ContragentName')} ({s.get('ContragentTaxNum', '')})"
                    sup_opts[label] = int(s.get("ContragentID"))
                    if best_sup and int(s.get("ContragentID")) == int(best_sup.get("ContragentID")):
                        default_sup_idx = s_i

                sel_store = st.selectbox("Склад", list(store_opts.keys()), key=f"st_{file_sig}")
                sel_reg = st.selectbox("Каса / Устройство", list(reg_opts.keys()), key=f"rg_{file_sig}")
                sel_sup = st.selectbox("Доставчик в I-CASH", list(sup_opts.keys()), index=default_sup_idx, key=f"sp_{file_sig}")
                doc_num_input = st.text_input("Номер на документ", value=doc_num, key=f"dn_{file_sig}")

                if st.button("Запиши чернова в I-CASH", key=f"push_icash_{file_sig}", type="primary"):
                    ok_draft, draft_res = ic.create_draft_delivery(
                        store_id=store_opts[sel_store],
                        cash_register_id=reg_opts[sel_reg],
                        contragent_id=sup_opts[sel_sup],
                        doc_number=doc_num_input,
                        rows=edited_df.to_dict(orient="records"),
                    )
                    if ok_draft:
                        st.success(f"Черновата е записана успешно! Операция № {draft_res['OperationID']} (добавени {draft_res['added_count']} реда).")
                        if draft_res.get("skipped"):
                            st.warning("Пропуснати редове: " + ", ".join(draft_res["skipped"]))
                    else:
                        st.error(str(draft_res))
            else:
                st.error(f"Грешка при вход в I-CASH: {login_data}")
