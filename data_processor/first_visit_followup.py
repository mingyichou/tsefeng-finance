"""
醫師初診追蹤（醫資系統「病患關懷追蹤名冊」）→ doctor_first_visit_followup（v19，院長 2026-12-30）

來源：醫資系統匯出的 xlsx，一位醫師、一個月、一個檔。系統不給標題也不給期間，
所以 **月份與醫師只能從檔名判讀**，**診所從內文判讀**（兩間診所匯出的檔名會一模一樣）。

檔名規則：
  {民國年月 5 碼}{醫師姓名}醫師初診追蹤.xlsx     例：11506胡舒婷醫師初診追蹤.xlsx → 2026-06、胡舒婷
  （瀏覽器重複下載的「… (1).xlsx」也接受）

檔案結構（sheet 名「病患關懷追蹤名冊1151229」）：
  R1  澤豐中醫診所(3807350271)  或  澤沛中醫診所（澤沛檔不帶代碼） ← 判讀診所只看表頭以上的標題列
  R2  12月29日病患關懷追蹤名冊
  R3  列印日期：115/12/29 15:21      列印人員：周明毅 ← 列印日（回診狀態會隨時間變，留作參考）
  R4  病患編號｜病患姓名｜出生日期｜手機｜地址｜…｜初診日期｜回診天數   ← 表頭
  R5~ 逐筆病患 —— **個資（姓名/電話/地址/身分證），本模組不讀、不回傳、不入庫**
  末列 總計回診 | [10]人 | 總計全部 | [20]人

欄位語意（院長 2026-12-30 釐清；名稱與實際意義相反，切勿照字面解讀）：
  「總計全部 [20]人」＝ 該醫師該月 **初診總人數** 20
  「總計回診 [10]人」＝ **應回診但未回診** 的人數 10（名冊列出的就是這些人）
  → 回診人數 ＝ 20 − 10 ＝ 10；回診率 ＝ 10 / 20 ＝ 50%

內建對帳：名冊列出的病患列數應等於「總計回診」數（19 份實測全部相等）；
不等時放進 meta["warnings"] 提醒，仍以總計列為準寫入。
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import IO

import pandas as pd

FILENAME_RE = re.compile(
    r"^(\d{5})\s*(.+?)\s*(?:醫師)?\s*初診追蹤(?:\s*\(\d+\))?\.xlsx$", re.IGNORECASE
)
_TOTAL_PREFIX = "總計"
_PRINTED_RE = re.compile(r"列印日期\s*[：:]\s*(\d{2,4})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{1,2})")
_CODE_RE = re.compile(r"\((\d{8,12})\)")
_NUM_RE = re.compile(r"(\d+)")
_HEADER_HINTS = ("病患編號", "病患姓名")
_TITLE_FALLBACK_ROWS = 3   # 找不到表頭時，標題區只看前 3 列（診所名／列印日期都在這）
_HEADER_SCAN_ROWS = 10


def _clean(v) -> str:
    if v is None:
        return ""
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        pass
    return str(v).replace("　", " ").strip()


def roc_month_to_service_month(roc: str) -> str:
    """'11506' → '2026-06-01'"""
    if not re.fullmatch(r"\d{5}", roc or ""):
        raise ValueError(f"民國年月格式錯誤：{roc}")
    year, month = int(roc[:3]) + 1911, int(roc[3:])
    if not 1 <= month <= 12:
        raise ValueError(f"民國年月的月份不合理：{roc}")
    return f"{year:04d}-{month:02d}-01"


def parse_filename(filename: str) -> dict:
    """'11506胡舒婷醫師初診追蹤.xlsx' → {roc_month, service_month, doctor_name}"""
    name = Path(filename).name
    m = FILENAME_RE.match(name)
    if not m:
        raise ValueError(
            f"檔名格式不符「{{民國年月5碼}}{{醫師}}醫師初診追蹤.xlsx」：{name}"
        )
    roc, doctor = m.group(1), m.group(2).strip()
    doctor = re.sub(r"醫師$", "", doctor).strip()   # 「11506醫師初診追蹤」→ 姓名空 → 拒絕
    if not doctor:
        raise ValueError(f"檔名缺醫師姓名：{name}")
    return {
        "roc_month": roc,
        "service_month": roc_month_to_service_month(roc),
        "doctor_name": doctor,
    }


def parse_printed_on(text: str) -> date | None:
    """'列印日期：115/12/29 15:21 …' → date(2026,12,29)；民國／西元都吃。"""
    m = _PRINTED_RE.search(text or "")
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 1000:
        y += 1911
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def detect_clinic(texts: list[str], clinics: list[dict]) -> dict | None:
    """從前幾列文字判讀診所。

    texts：**標題區**（表頭「病患編號」列以上，通常 R1~R3）的儲存格文字，依出現順序。
           ⚠️ 絕不可把病患列餵進來：備註欄常寫「幾乎都在澤豐」之類，會誤判成第二間診所。
    clinics: [{id, short_name, code}]（code 可缺）。
    判讀順序：
      1. 健保機構代碼「(3807350271)」（澤豐檔 A1 有帶，最可靠）
      2. 簡稱 澤豐／澤沛：逐格比對，**取第一個含診所名的儲存格**（即 A1）；
         同一格同時含兩間才算無法判讀。
    都沒命中 → None（呼叫端決定要報錯或讓使用者手選）。
    """
    texts = [t for t in texts if t]
    joined = " ".join(texts)
    codes = set(_CODE_RE.findall(joined))
    code_hits = {
        c["id"]: f"機構代碼 {_clean(c.get('code'))}"
        for c in clinics if _clean(c.get("code")) and _clean(c.get("code")) in codes
    }
    if len(code_hits) > 1:
        raise ValueError("內文同時出現多間診所的機構代碼：" + "、".join(code_hits.values()))
    if code_hits:
        cid, how = next(iter(code_hits.items()))
        return {"clinic_id": cid, "how": how}

    for t in texts:
        name_hits = {
            c["id"]: f"名稱含「{_clean(c.get('short_name'))}」"
            for c in clinics
            if _clean(c.get("short_name")) and _clean(c.get("short_name")) in t
        }
        if len(name_hits) > 1:
            raise ValueError(
                f"同一格同時出現多間診所名，無法判讀：{t[:40]}（" + "、".join(name_hits.values()) + "）"
            )
        if name_hits:
            cid, how = next(iter(name_hits.items()))
            return {"clinic_id": cid, "how": how}
    return None


def _parse_total_row(cells: list[str]) -> dict[str, int]:
    """['總計回診', '[9]人', '總計全部', '[20]人'] → {'回診': 9, '全部': 20}

    數字可能黏在同一格（總計回診[9]人）或在右邊第一個非空格。
    """
    out: dict[str, int] = {}
    for i, t in enumerate(cells):
        if not t.startswith(_TOTAL_PREFIX):
            continue
        label = t[len(_TOTAL_PREFIX):].strip()
        m = _NUM_RE.search(label)
        if m:
            num = int(m.group(1))
            label = label[: m.start()].strip()
        else:
            nxt = next((c for c in cells[i + 1:] if c), "")
            m2 = _NUM_RE.search(nxt)
            if not m2:
                continue
            num = int(m2.group(1))
        out[label] = num
    return out


def parse_first_visit_followup(
    file_obj: IO,
    source_filename: str,
    clinics: list[dict],
    name_to_doctor_id: dict[str, int],
) -> tuple[dict, dict]:
    """解析一份醫師初診追蹤 xlsx → (record, meta)。

    record：可直接 upsert 進 doctor_first_visit_followup 的 dict
            （clinic_id, doctor_id, service_month, first_visit_total, not_returned,
              printed_on, source_filename）；回診人數／回診率由 DB generated column 算。
    meta  ：顯示用（doctor_name, clinic_how, returned, return_rate, listed_rows, warnings…）。
    Raises ValueError：檔名不符、找不到診所、找不到總計列、醫師不在 doctors 表、數字矛盾。
    """
    info = parse_filename(source_filename)
    doctor_name = info["doctor_name"]

    df = pd.read_excel(file_obj, sheet_name=0, header=None, dtype=object)
    if df.empty:
        raise ValueError("檔案沒有內容")
    grid = [[_clean(v) for v in row] for row in df.itertuples(index=False, name=None)]

    header_idx = next(
        (i for i, row in enumerate(grid[:_HEADER_SCAN_ROWS])
         if any(h in row for h in _HEADER_HINTS)),
        None,
    )
    # 標題區 = 表頭列以上（R1~R3）；找不到表頭才退回前 3 列。
    # 絕不掃病患列：備註欄常有「幾乎都在澤豐」之類字樣，會把澤沛檔誤判成兩間診所。
    title_rows = grid[:header_idx] if header_idx else grid[:_TITLE_FALLBACK_ROWS]
    head_texts = [t for row in title_rows for t in row if t]
    clinic = detect_clinic(head_texts, clinics)
    if clinic is None:
        raise ValueError(
            "標題列找不到診所名稱／機構代碼（A1 應為「澤豐中醫診所(3807350271)」或「澤沛中醫診所」）"
        )
    printed_on = next(
        (parse_printed_on(t) for t in head_texts if "列印日期" in t), None
    )
    total_idx = next(
        (i for i in range(len(grid) - 1, -1, -1)
         if any(t.startswith(_TOTAL_PREFIX) for t in grid[i])),
        None,
    )
    if total_idx is None:
        raise ValueError("找不到「總計回診／總計全部」那一列")
    totals = _parse_total_row(grid[total_idx])
    total_all = next((v for k, v in totals.items() if "全部" in k), None)
    not_returned = next((v for k, v in totals.items() if "回診" in k), None)
    if total_all is None or not_returned is None:
        raise ValueError(
            "總計列缺「總計全部」或「總計回診」："
            + " | ".join(t for t in grid[total_idx] if t)
        )
    if not_returned > total_all:
        raise ValueError(
            f"「總計回診」{not_returned} 大於「總計全部」{total_all}，檔案異常"
        )

    warnings: list[str] = []
    listed_rows = 0
    if header_idx is None or header_idx >= total_idx:
        warnings.append("找不到表頭列（病患編號／病患姓名），略過名冊筆數對帳")
    else:
        listed_rows = sum(1 for row in grid[header_idx + 1: total_idx] if any(row))
        if listed_rows != not_returned:
            warnings.append(
                f"名冊列出 {listed_rows} 人，與「總計回診」{not_returned} 不符（以總計列為準）"
            )

    if doctor_name not in name_to_doctor_id:
        raise ValueError(
            f"檔名醫師「{doctor_name}」不在 doctors 表（請先到醫師主檔新增）"
        )

    returned = total_all - not_returned
    record = {
        "clinic_id": clinic["clinic_id"],
        "doctor_id": name_to_doctor_id[doctor_name],
        "service_month": info["service_month"],
        "first_visit_total": total_all,
        "not_returned": not_returned,
        "printed_on": printed_on.isoformat() if printed_on else None,
        "source_filename": Path(source_filename).name,
    }
    meta = {
        **info,
        "clinic_id": clinic["clinic_id"],
        "clinic_how": clinic["how"],
        "returned": returned,
        "return_rate": (returned / total_all) if total_all else None,
        "listed_rows": listed_rows,
        "printed_on": printed_on,
        "warnings": warnings,
    }
    return record, meta
