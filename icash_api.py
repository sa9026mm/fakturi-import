import hashlib
import hmac
import math
import time
import requests


def _safe_float(val, default=0.0):
    if val is None:
        return default
    try:
        f = float(val)
        return default if math.isnan(f) or math.isinf(f) else f
    except (ValueError, TypeError):
        return default


class ICashClient:
    def __init__(self, base_url, api_key, secret_key, warehouse_id, user_id=2):
        self.base_url = base_url.rstrip("/")
        self.api_key = str(api_key).strip()
        self.secret_key = str(secret_key).strip()
        self.warehouse_id = str(warehouse_id).strip()
        self.user_id = str(user_id).strip()
        self.session_id = ""
        self.counter = 0

    def _sign(self):
        self.counter += 1
        nonce = int(time.time()) + self.counter
        message = f"{nonce}{self.warehouse_id}{self.api_key}".encode("utf-8")
        signature = hmac.new(self.secret_key.encode("utf-8"), message, hashlib.sha256).hexdigest().upper()
        return nonce, signature

    def _post(self, endpoint, extra_params=None):
        nonce, signature = self._sign()
        payload = {
            "api_key": self.api_key,
            "nonce": nonce,
            "signature": signature,
        }
        if self.session_id:
            payload["ses"] = self.session_id
        if extra_params:
            payload.update(extra_params)

        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        resp = requests.post(url, data=payload, timeout=20)
        resp.raise_for_status()
        return resp.json()

    def login(self):
        res = self._post("login", {
            "WareHouseID": self.warehouse_id,
            "UserID": self.user_id,
            "details": "YES"
        })
        if res.get("status") == 1:
            self.session_id = res["data"]["session_id"]
            return True, res["data"]
        return False, res.get("error_message", "Грешка при вход в I-CASH")

    def get_suppliers(self):
        all_suppliers = []
        offset = 0
        limit = 100
        while True:
            res = self._post("get-contragents", {"offset": offset, "count": limit})
            if res.get("status") != 1:
                break
            data = res.get("data", {})
            if isinstance(data, list):
                batch = data
                total = len(batch)
            else:
                batch = data.get("Data", data.get("data", []))
                total = int(data.get("TotalRecords", len(batch)))
            if not batch:
                break
            all_suppliers.extend(batch)
            offset += len(batch)
            if offset >= total or len(batch) < limit:
                break
        return all_suppliers

    def create_draft_delivery(self, store_id, cash_register_id, contragent_id, doc_number, rows, doc_date=""):
        clean_doc_num = str(doc_number or "").strip()
        clean_doc_date = str(doc_date or "").strip()

        op_params = {
            "ImportSource": "FakturiApp",
            "ImportRefID": clean_doc_num[:30],
            "OperationType": "Delivery",
            "CashRegisterID": int(cash_register_id),
            "StoreID": int(store_id),
            "Comment": f"Фактура № {clean_doc_num}" if clean_doc_num else "Автоматичен импорт от FakturiApp"
        }
        if clean_doc_date:
            op_params["Date"] = clean_doc_date
        if contragent_id:
            op_params["ContragentID"] = int(contragent_id)

        op_res = self._post("new-operation", op_params)
        if op_res.get("status") != 1:
            return False, f"Грешка при създаване на операция: {op_res.get('error_message', op_res)}"

        operation_id = op_res["data"]["OperationID"]
        added_count = 0
        skipped = []

        for r in rows:
            art_no = r.get("Артикулен номер")
            art_num_float = _safe_float(art_no, default=-1.0)
            if art_num_float <= 0:
                skipped.append(str(r.get("_Проверка (Фактура -> Номенклатура)") or r.get("Артикул") or "Неизвестен ред"))
                continue

            inv_id = str(int(art_num_float))
            qty = _safe_float(r.get("Kоличество"), default=0.0)
            if qty <= 0:
                skipped.append(f"Арт № {inv_id}: нулево или невалидно количество")
                continue

            price = _safe_float(r.get("Доставна цена без ДДС"), default=0.0)
            if price <= 0:
                price = 0.0001

            row_res = self._post("add-operation-sale-item", {
                "OperationID": operation_id,
                "SaleItemInventoryID": inv_id,
                "Qty": qty,
                "SaleItemSinglePrice": price
            })
            if row_res.get("status") == 1:
                added_count += 1
            else:
                skipped.append(f"Арт № {inv_id}: {row_res.get('error_message', 'грешка')}")

        return True, {
            "OperationID": operation_id,
            "added_count": added_count,
            "skipped": skipped
        }