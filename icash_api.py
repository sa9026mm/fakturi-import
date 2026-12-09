import time
import hmac
import hashlib
import json
import urllib.request
import urllib.parse


class ICashClient:
    def __init__(self, base_url, api_key, secret_key, warehouse_id, user_id="2"):
        self.base_url = base_url.rstrip("/")
        self.api_key = str(api_key).strip()
        self.secret_key = str(secret_key).strip()
        self.warehouse_id = str(warehouse_id).strip()
        self.user_id = str(user_id).strip()
        self.session_id = None
        self.nonce_counter = 0
        self.system_settings = {}

    def _next_nonce(self):
        self.nonce_counter += 1
        return int(time.time()) + self.nonce_counter

    def _sign(self, nonce):
        msg = f"{nonce}{self.warehouse_id}{self.api_key}".encode("utf-8")
        return hmac.new(self.secret_key.encode("utf-8"), msg, hashlib.sha256).hexdigest().upper()

    def _post(self, endpoint, extra_params=None, include_session=True):
        nonce = self._next_nonce()
        signature = self._sign(nonce)
        payload = {
            "api_key": self.api_key,
            "nonce": nonce,
            "signature": signature,
        }
        if include_session and self.session_id:
            payload["ses"] = self.session_id
        if extra_params:
            for k, v in extra_params.items():
                if v is not None:
                    payload[k] = v

        data_encoded = urllib.parse.urlencode(payload).encode("utf-8")
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        req = urllib.request.Request(
            url,
            data=data_encoded,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "Streamlit-Fakturi-Import/1.0"
            },
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw)

    def login(self):
        res = self._post(
            "login",
            extra_params={
                "WareHouseID": self.warehouse_id,
                "UserID": self.user_id,
                "details": "YES"
            },
            include_session=False
        )
        if res.get("status") == 1:
            data = res.get("data", {})
            self.session_id = data.get("session_id")
            self.system_settings = data.get("systemSettings", {}) or {}
            return True, data
        return False, res.get("error_message", "Неизвестна грешка при вход в I-CASH")

    def get_suppliers(self):
        all_suppliers = []
        offset = 0
        page_size = 100
        while True:
            res = self._post(
                "get-contragents",
                extra_params={
                    "ContragentActive": 1,
                    "offset": offset,
                    "count": page_size
                }
            )
            if res.get("status") != 1:
                break
            data = res.get("data", {})
            batch = data.get("Data", []) if isinstance(data, dict) else []
            if not batch:
                break
            for item in batch:
                ctype = str(item.get("ContragentType", "")).upper()
                if "SUPPLIER" in ctype or not ctype:
                    all_suppliers.append(item)
            total = int(data.get("TotalRecords", 0) or 0)
            offset += len(batch)
            if offset >= total or len(batch) < page_size:
                break
        return all_suppliers

    def add_supplier(self, name, eik, city="София", address="", mol=""):
        clean_eik = "".join(ch for ch in str(eik or "") if ch.isdigit())
        params = {
            "ContragentName": str(name).strip()[:100],
            "ContragentType": "SUPPLIER",
            "ContragentCountryCode": "BG",
            "ContragentCityName": str(city or "София").strip()[:70],
            "ContragentAddress": str(address or "").strip()[:100],
            "ContragentTaxNum": clean_eik[:15],
            "ContragentVatRegistered": 1 if clean_eik else 0,
            "ContragentVatNum": f"BG{clean_eik}" if clean_eik else "",
            "ContragentMOL": str(mol or "").strip()[:60],
            "ContragentAlbaniaTaxNumType": "TAX"
        }
        res = self._post("add-contragent", extra_params=params)
        if res.get("status") == 1:
            cid = res.get("data", {}).get("ContragentID")
            return True, cid
        return False, res.get("error_message", "Грешка при създаване на доставчик")

    def create_draft_delivery(self, store_id, cash_register_id, contragent_id, doc_number, doc_date, rows):
        if not self.session_id:
            ok, info = self.login()
            if not ok:
                return False, f"Неуспешен вход в I-CASH: {info}"

        comment_parts = []
        if doc_number:
            comment_parts.append(f"Фактура № {doc_number}")
        if doc_date:
            comment_parts.append(f"от {doc_date}")
        comment_str = " ".join(comment_parts)[:255]

        op_params = {
            "ImportSource": "FakturiImport",
            "ImportRefID": str(doc_number or "")[:30],
            "OperationType": "Delivery",
            "CashRegisterID": int(cash_register_id),
            "StoreID": int(store_id),
            "Comment": comment_str
        }
        if contragent_id is not None:
            op_params["ContragentID"] = int(contragent_id)

        op_res = self._post("new-operation", extra_params=op_params)
        if op_res.get("status") != 1:
            return False, f"Грешка при създаване на чернова: {op_res.get('error_message', op_res)}"

        operation_id = op_res.get("data", {}).get("OperationID")
        if not operation_id:
            return False, "I-CASH не върна OperationID при създаване на черновата."

        added_count = 0
        skipped = []

        for idx, r in enumerate(rows):
            art_val = r.get("Артикулен номер")
            art_name = str(r.get("Артикул") or r.get("_Проверка (Фактура -> Номенклатура)") or f"Ред {idx+1}")
            if art_val is None or str(art_val).strip() == "" or str(art_val).lower() == "nan":
                skipped.append(art_name)
                continue
            try:
                inv_id = str(int(float(art_val)))
            except Exception:
                skipped.append(art_name)
                continue

            qty = float(r.get("Kоличество") or r.get("Количество") or 0)
            if qty <= 0:
                continue

            price_with_vat = float(r.get("Доставна цена с ДДС") or 0.0)
            price_no_vat = float(r.get("Доставна цена без ДДС") or 0.0)
            if price_with_vat <= 0 and price_no_vat > 0:
                price_with_vat = round(price_no_vat * 1.20, 5)

            item_params = {
                "OperationID": int(operation_id),
                "SaleItemInventoryID": inv_id,
                "Qty": round(qty, 5),
                "SaleItemSinglePrice": round(price_with_vat, 5),
                "SinglePriceWithoutVAT": round(price_no_vat, 5),
                "SaleItemDiscount": 0
            }
            add_res = self._post("add-operation-sale-item", extra_params=item_params)
            if add_res.get("status") == 1:
                added_count += 1
            else:
                err_m = add_res.get("error_message", "грешка")
                skipped.append(f"{art_name} (Арт {inv_id}: {err_m})")

        return True, {
            "OperationID": operation_id,
            "added_count": added_count,
            "skipped": skipped,
            "doc_number": doc_number,
            "doc_date": doc_date
        }
