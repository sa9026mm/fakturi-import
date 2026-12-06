import hashlib
import time
import requests


class ICashClient:
    def __init__(self, base_url, api_key, secret_key, stock_id, user_id=2):
        self.base_url = base_url.rstrip("/")
        self.api_key = str(api_key).strip()
        self.secret_key = str(secret_key).strip()
        self.stock_id = str(stock_id).strip()
        self.user_id = int(user_id) if str(user_id).strip().isdigit() else 2
        self.session_id = ""

    def _sign(self, payload_json):
        ts = str(int(time.time()))
        raw = f"{self.api_key}{self.secret_key}{ts}{payload_json}"
        sig = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return ts, sig

    def _post(self, endpoint, params_dict):
        import json
        payload_json = json.dumps(params_dict, ensure_ascii=False, separators=(",", ":"))
        ts, sig = self._sign(payload_json)
        headers = {
            "Content-Type": "application/json",
            "X-Api-Key": self.api_key,
            "X-Timestamp": ts,
            "X-Signature": sig,
        }
        if self.session_id:
            headers["X-Session-Id"] = self.session_id
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        r = requests.post(url, data=payload_json.encode("utf-8"), headers=headers, timeout=20)
        return r.json()

    def login(self):
        wh_id = int(self.stock_id) if self.stock_id.isdigit() else 1
        res = self._post("login", {"WareHouseID": wh_id, "UserID": self.user_id})
        if res.get("status") == 1:
            self.session_id = res["data"]["session_id"]
            return True, res["data"]
        return False, res.get("error_message", "Грешка при вход в I-CASH")

    def get_suppliers(self):
        res = self._post("get-contragents", {"count": 100})
        if res.get("status") == 1:
            data = res.get("data", {})
            if isinstance(data, list):
                return data
            return data.get("Data", data.get("data", []))
        return []

    def create_draft_delivery(self, store_id, cash_register_id, contragent_id, doc_number, rows, doc_date=""):
        op_params = {
            "ImportSource": "FakturiApp",
            "ImportRefID": str(doc_number)[:30],
            "OperationType": "Delivery",
            "CashRegisterID": int(cash_register_id),
            "StoreID": int(store_id),
            "DocumentNumber": str(doc_number).strip(),
            "DocumentType": 1,
            "PriceType": 2,
            "Comment": f"Автоматичен импорт от фактура № {doc_number}"
        }
        if doc_date:
            op_params["DocumentDate"] = str(doc_date).strip()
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
            if art_no is None or str(art_no).strip() == "" or str(art_no) == "nan":
                skipped.append(r.get("_Проверка (Фактура -> Номенклатура)", "Неизвестен ред"))
                continue

            inv_id = str(int(float(art_no)))
            qty = float(r.get("Kоличество", 0))
            price = float(r.get("Доставна цена без ДДС", 0))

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
