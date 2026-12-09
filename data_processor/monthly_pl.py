"""
月度實帳收支（v4 — 院長 2026-05-05 大前提）

3 個收支主體：周明毅院長個人 / 澤豐中醫診所 / 澤沛中醫診所。
本檔只計「澤豐」「澤沛」兩家診所的實帳收支。
周院長個人財務、跨月實質損益（屬前月）— 之後另做。

模式：N 月帳上實際發生的款項記在 N 月。
跨月歸屬（屬前月）只在 item dict 用 attribution_month 標註，
**不**用於本月合計。

澤豐：
  收入 = 玉山逐筆入帳 + x6 豐沛金流入帳 + x8 現金存入 + x10 手 KEY 收入
  支出 = 玉山逐筆出帳（排除轉到 668979072975 周院長個人 + 0347940007803
         澤豐自家中信）+ x3 澤豐現金支出 + x9 謝松坊薪資 + x10 手 KEY 支出
         + x12 澤豐合約支出 + x13 周院長薪資

澤沛（沒混到私人財務）：
  收入 = 玉山逐筆入帳 + 中信逐筆入帳 + x10 手 KEY 收入
  支出 = 玉山逐筆出帳 + 中信逐筆出帳 + x10 手 KEY 支出
  中信 3 筆固定 settle 保留 settle_kind 分類（x5/x6/x7），
  月份用 transaction_date 當月（不再用標籤月歸屬）。

不在澤豐實帳：
  x2（玉山→中信轉入，已被排除規則涵蓋）
  x5（澤沛→周院長現金支出結算）— 屬周院長個人，由澤沛端記出
  x7（澤沛→周院長合約結算）— 屬周院長個人，由澤沛端記出
  x4（澤沛 N-1 月現金支出，由周院長代墊）— 屬周院長個人，全系統不記
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


# ─── 帳號 / 標籤辨識 ──────────────────────────────────────
ZHOU_PERSONAL_TAIL = "0668979072975"      # 周院長個人玉山帳尾號（澤豐玉山戶要排除）
ZEFENG_CTBC_TAIL = "0347940007803"        # 澤豐自家中信帳號末段（舊帳；保留向後相容）
DEFAULT_ZHOU_ACCOUNTS = [
    "0668979072975",    # 院長個人玉山
    "137540125004",     # 澤豐&個人中信
]


def _normalize(text: str) -> str:
    """全形 → 半形 + 英數標準化（NFKC）— 處理「沛２月」「沛ｔｏ豐」等"""
    import unicodedata
    if not text:
        return ""
    return unicodedata.normalize("NFKC", text)


def _zepei_settle_kind(text: str) -> str | None:
    """
    判斷澤沛 ↔ 澤豐 之間的 3 筆固定 settle（用 note/summary 關鍵字，不判月份）：

    院長 note 寫法多種變體，全部容忍：
      - x6_fengpei  「豐沛金流」「沛豐金流」「澤沛金流」「沛to豐」「沛 to 豐」
      - x5_cash    「現金支出」「現支」（如「澤沛１２月現支」）
      - x7_contract 含「合約」

    順序：先 x6（含「金流」字樣多種變體）→ x5（現金/現支）→ x7（合約）
    其他（房租、傳單等）回 None
    """
    if not text:
        return None
    s = _normalize(text)
    if any(k in s for k in ("豐沛金流", "沛豐金流", "澤沛金流", "沛to豐", "沛 to 豐")):
        return "x6_fengpei"
    if "現金支出" in s or "現支" in s:
        return "x5_cash"
    if "合約" in s:
        return "x7_contract"
    return None


def _digits_only(s: str) -> str:
    return "".join(c for c in (s or "") if c.isalnum())


def _is_zhou_personal_transfer(counterparty: str) -> bool:
    """澤豐玉山戶對方帳號是周院長個人（含 668979072975）— 出入帳都排除"""
    return ZHOU_PERSONAL_TAIL.lstrip("0") in _digits_only(counterparty)


def _is_zefeng_ctbc_internal(counterparty: str) -> bool:
    """澤豐玉山戶對方帳號是澤豐自家中信（內部移轉）— 出入帳都排除"""
    return ZEFENG_CTBC_TAIL.lstrip("0") in _digits_only(counterparty)


def _read_zhou_accounts(sb) -> list[str]:
    """讀 system_settings.zhou_personal_accounts；失敗回預設值。"""
    import json
    try:
        rows = (
            sb.table("system_settings").select("value")
            .eq("key", "zhou_personal_accounts").limit(1).execute().data
        )
    except Exception:
        return list(DEFAULT_ZHOU_ACCOUNTS)
    if not rows:
        return list(DEFAULT_ZHOU_ACCOUNTS)
    v = rows[0].get("value")
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        try:
            parsed = json.loads(v)
            if isinstance(parsed, list):
                return parsed
        except (ValueError, TypeError):
            pass
    return list(DEFAULT_ZHOU_ACCOUNTS)


def _is_internal_account(counterparty: str, accounts: list[str]) -> bool:
    """對方帳號末段 in 院長 / 澤豐中信 帳號清單 → 視為內部移轉 / 院長個人。"""
    cp = _digits_only(counterparty)
    for acc in accounts:
        a = (acc or "").lstrip("0")
        if a and a in cp:
            return True
    return False


def _nearest_year_month(mo: int, fallback: str | None) -> str:
    """只有月份沒有年份時，挑離 fallback（ISO 月份；通常是服務月的前一月）最近的那一年。
    例：fallback=2026-12（2027-01 結算 12 月）、備註「沛12月」→ 2026-12；
        fallback=2027-01、備註「沛1月」→ 2027-01。沒有 fallback → 以今天為基準。"""
    from datetime import date as _date
    if fallback and len(fallback) >= 7:
        fy, fm = int(fallback[:4]), int(fallback[5:7])
    else:
        today = _date.today()
        fy, fm = today.year, today.month
    base = fy * 12 + fm
    best_y = min((fy - 1, fy, fy + 1), key=lambda y: abs((y * 12 + mo) - base))
    return f"{best_y:04d}-{mo:02d}-01"


def _extract_attr_month_from_desc(desc: str, fallback: str | None = None) -> str | None:
    """
    從 manual_annotation.description 或 csv note 抓「11502 / 11504 / 沛N月」格式
    並轉成 ISO 月份字串（"2026-02-01"）。抓不到回 fallback。

    年份（v18 跨年度修正，2026-12-09）：
      - 「11502」「11612」帶民國年 → 直接換算（舊版把年份寫死 2026，116 年起會全部標錯年；
        且舊正規式 11(\\d{2}) 對「11502」會抓到「50」而根本比不到）。
      - 「沛N月」「N月」只有月份 → 取離 fallback 最近的那一年（跨年 1 月結算 12 月 → 前一年）。
    """
    if not desc:
        return fallback
    import re
    s = _normalize(desc)
    # 「11502」「11612」格式（民國 3 碼年 + 2 碼月；前後不能再接數字，避免抓到金額）
    m = re.search(r"(?<!\d)(1[0-3]\d)(0[1-9]|1[0-2])(?!\d)", s)
    if m:
        return f"{int(m.group(1)) + 1911:04d}-{int(m.group(2)):02d}-01"
    # 「沛 N 月」「N 月」格式 — 年份取離 fallback 最近者
    m = re.search(r"(?:沛|澤沛)?\s*(\d{1,2})\s*月", s)
    if m:
        mo = int(m.group(1))
        if 1 <= mo <= 12:
            return _nearest_year_month(mo, fallback)
    return fallback


# ============================================================================
# Dataclasses
# ============================================================================


@dataclass
class ZepeiMonthly:
    """澤沛實帳（玉山+中信全記，含 3 筆 settle 分類）"""
    service_month: str

    # 玉山健保戶（逐筆，amount 存正值；direction 看放在 inflow/outflow list）
    esun_inflow_items: list = field(default_factory=list)
    esun_outflow_items: list = field(default_factory=list)
    # 中信進出戶（逐筆；outflow 含 settle_kind 標註）
    ctbc_inflow_items: list = field(default_factory=list)
    ctbc_outflow_items: list = field(default_factory=list)
    # 手 KEY x10
    x10_income_items: list = field(default_factory=list)
    x10_expense_items: list = field(default_factory=list)
    # x5 現金結算的「前月現金支出」逐筆明細（cash_expense 表，
    # 由澤沛現金支出檔上傳）— 僅供對帳顯示，不入合計
    # （實際金流已由中信 x5 settle 交易記帳，避免重複計算）
    x5_detail_items: list = field(default_factory=list)
    # 醫師薪資現金給付（v13：現金收入記 gross、存入前先扣的給薪額 → 隱形支出）
    cash_salary_pay_items: list = field(default_factory=list)
    # 🔴 院長私人帳務排除明細（診斷顯示用，不入合計）
    private_excluded_items: list = field(default_factory=list)
    # 🔴 標記了但沒配對到任何交易的備註（UI 警示用）
    private_unmatched_items: list = field(default_factory=list)

    @property
    def cash_salary_pay_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.cash_salary_pay_items)

    @property
    def x5_detail_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.x5_detail_items)

    @property
    def esun_inflow_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.esun_inflow_items)

    @property
    def esun_outflow_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.esun_outflow_items)

    @property
    def ctbc_inflow_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.ctbc_inflow_items)

    @property
    def ctbc_outflow_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.ctbc_outflow_items)

    @property
    def x10_income_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.x10_income_items)

    @property
    def x10_expense_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.x10_expense_items)

    # 3 筆 settle 細分（已含於 ctbc_outflow_total，僅供識別顯示）
    @property
    def cash_settle_outflow(self) -> int:
        return sum(
            it.get("amount", 0) for it in self.ctbc_outflow_items
            if it.get("settle_kind") == "x5_cash"
        )

    @property
    def fengpei_outflow(self) -> int:
        return sum(
            it.get("amount", 0) for it in self.ctbc_outflow_items
            if it.get("settle_kind") == "x6_fengpei"
        )

    @property
    def contract_settle_outflow(self) -> int:
        return sum(
            it.get("amount", 0) for it in self.ctbc_outflow_items
            if it.get("settle_kind") == "x7_contract"
        )

    @property
    def total_income(self) -> int:
        return (
            self.esun_inflow_total + self.ctbc_inflow_total
            + self.x10_income_total
        )

    @property
    def total_expense(self) -> int:
        return (
            self.esun_outflow_total + self.ctbc_outflow_total
            + self.x10_expense_total
            + self.cash_salary_pay_total
        )

    @property
    def net(self) -> int:
        return self.total_income - self.total_expense


@dataclass
class ZefengMonthly:
    """澤豐實帳（玉山逐筆 — 排除個人轉帳；中信只取 x6/x8；隱形 x3/x9/x12/x13；x10 手 KEY）"""
    service_month: str

    # 玉山健保戶（已排除：→ 周院長個人 / → 澤豐自家中信）
    esun_inflow_items: list = field(default_factory=list)
    esun_outflow_items: list = field(default_factory=list)

    # 中信進出戶（混戶 — 只抓 x6 + x8）
    x6_fengpei_settle: int = 0
    x6_items: list = field(default_factory=list)
    x8_zefeng_cash_revenue: int = 0
    x8_items: list = field(default_factory=list)
    # 中信「現金/存款機」入帳但沒 manual_annotation 對應的（視為個人存款，未認列 x8）
    # — 用於診斷 UI 顯示，不入合計
    x8_unmatched_items: list = field(default_factory=list)

    # 中信餘額（資訊用，不入合計）
    x1_prev_balance: int = 0
    x11_current_balance: int = 0

    # 隱形支出
    x3_zefeng_cash_expense: int = 0
    x3_items: list = field(default_factory=list)
    x9_offsite_staff_pay: int = 0
    x9_items: list = field(default_factory=list)
    x12_zefeng_contract_expense: int = 0
    x12_items: list = field(default_factory=list)
    x13_zhou_doctor_salary: int = 0
    x13_items: list = field(default_factory=list)
    # x14 醫師薪資現金給付（v13：x8 記 gross、存入前先扣的給薪額 → 隱形支出）
    x14_cash_salary_pay: int = 0
    x14_items: list = field(default_factory=list)

    # 手 KEY x10
    x10_income_items: list = field(default_factory=list)
    x10_expense_items: list = field(default_factory=list)

    # 🔴 院長私人帳務排除明細（診斷顯示用，不入合計）
    private_excluded_items: list = field(default_factory=list)
    # 🔴 標記了但沒配對到任何交易的備註（UI 警示用）
    private_unmatched_items: list = field(default_factory=list)

    @property
    def esun_inflow_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.esun_inflow_items)

    @property
    def esun_outflow_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.esun_outflow_items)

    @property
    def x10_income_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.x10_income_items)

    @property
    def x10_expense_total(self) -> int:
        return sum(it.get("amount", 0) for it in self.x10_expense_items)

    @property
    def total_income(self) -> int:
        return (
            self.esun_inflow_total
            + self.x6_fengpei_settle
            + self.x8_zefeng_cash_revenue
            + self.x10_income_total
        )

    @property
    def total_expense(self) -> int:
        return (
            self.esun_outflow_total
            + self.x3_zefeng_cash_expense
            + self.x9_offsite_staff_pay
            + self.x10_expense_total
            + self.x12_zefeng_contract_expense
            + self.x13_zhou_doctor_salary
            + self.x14_cash_salary_pay
        )

    @property
    def net(self) -> int:
        return self.total_income - self.total_expense


@dataclass
class CheckExpenseMonth:
    """支票支出（兩家共用，獨立項目；不入合計趨勢圖）"""
    service_month: str
    total: int = 0
    by_vendor: dict = field(default_factory=dict)
    by_bank: dict = field(default_factory=dict)
    raw_items: list = field(default_factory=list)


# ============================================================================
# Helpers
# ============================================================================


def _next_month(service_month: str) -> str:
    d = date.fromisoformat(service_month)
    if d.month == 12:
        return date(d.year + 1, 1, 1).isoformat()
    return date(d.year, d.month + 1, 1).isoformat()


def _prev_month(service_month: str) -> str:
    d = date.fromisoformat(service_month)
    if d.month == 1:
        return date(d.year - 1, 12, 1).isoformat()
    return date(d.year, d.month - 1, 1).isoformat()


def _sum_amount(rows: list[dict], field_name: str = "amount") -> int:
    return sum((r.get(field_name) or 0) for r in rows)


def _get_bank_account_id(sb, clinic_id: int, account_type: str) -> int | None:
    resp = (
        sb.table("bank_accounts").select("id")
        .eq("clinic_id", clinic_id).eq("account_type", account_type)
        .execute().data
    )
    return resp[0]["id"] if resp else None


def _fetch_bank_transactions(sb, account_id: int, service_month: str) -> list[dict]:
    next_month = _next_month(service_month)
    return (
        sb.table("bank_transactions")
        .select("transaction_date, summary, amount, counterparty, channel, note, memo_month")
        .eq("account_id", account_id)
        .gte("transaction_date", service_month)
        .lt("transaction_date", next_month)
        .order("transaction_date").order("id")
        .execute().data
    )


def _bank_item(
    tx: dict, *,
    attribution_month: str | None = None,
    settle_kind: str | None = None,
) -> dict:
    """銀行交易 → UI/合計用 item dict（amount 在 outflow 場景由呼叫端轉正）"""
    return {
        "transaction_date": tx.get("transaction_date"),
        "summary": tx.get("summary") or "",
        "counterparty": tx.get("counterparty") or "",
        "amount": tx.get("amount") or 0,
        "note": tx.get("note") or "",
        "channel": tx.get("channel") or "",
        "settle_kind": settle_kind,
        "attribution_month": attribution_month,
    }


_ANN_CASH_COLS = ("entry_date, amount, description, form, clinic_id, "
                  "category, gross_amount, cash_salary_deduction")
_ANN_CASH_COLS_LEGACY = ("entry_date, amount, description, form, clinic_id, "
                         "category")


def _fetch_cash_ann(sb, account: str, month_start: str, month_end: str,
                    clinic_id: int | None = None) -> list[dict]:
    """抓現金入帳對應的金流備註（含 v13 gross 欄位；migration 未跑自動 fallback）。

    clinic_id=None 抓「未指定診所」的列；給 int 抓該診所的列。
    排除 memo_only（只記帳）與 capital_injection（股東注資）——
    兩者都不該和銀行存款配對。
    """
    def _q(cols):
        q = (
            sb.table("manual_annotation").select(cols)
            .eq("scope", "診所").in_("form", ["存現", "轉入"])
            .eq("account", account)
            .gte("entry_date", month_start).lt("entry_date", month_end)
        )
        if clinic_id is None:
            q = q.is_("clinic_id", "null")
        else:
            q = q.eq("clinic_id", clinic_id)
        return q.execute().data

    try:
        rows = _q(_ANN_CASH_COLS)
    except Exception:
        rows = _q(_ANN_CASH_COLS_LEGACY)
    return [r for r in rows if not r.get("category")]


PRIVATE_FEE_TOLERANCE = 50   # 跨行轉帳手續費（15/30/40 元）併入扣款的容差


def _make_private_excluder(sb, account: str, month_start: str, month_end: str):
    """category='director_personal'（🔴 院長私人帳務）排除器。

    院長手 KEY 標記帳戶裡的私人進出，符合的銀行交易完全排除於
    實帳金流與損益分析的收入與支出。

    比對順序（每筆備註只消耗一次，避免同額多筆交易被同一備註全排掉）：
      1. (entry_date, |amount|) 精準
      2. 金額唯一（容日期差幾天）
      3. 同日 + 金額差 ≤ 50（吸收跨行轉帳手續費 15/30/40 併入扣款，
         如 KEY 3,000,000 實扣 3,000,040）
    form 有填（轉入/存現=入、轉出/領現=出）時方向必須相符。

    Returns:
        excluded(tx) -> dict | None：命中回傳該備註列，未命中回 None。
        excluded.unmatched() -> list[dict]：跑完所有交易後仍未配對的備註
        （供 UI 警示——通常是金額含手續費不符或被拆成多筆轉帳）。
    """
    try:
        rows = (
            sb.table("manual_annotation")
            .select("id, entry_date, amount, description, form")
            .eq("category", "director_personal").eq("account", account)
            .gte("entry_date", month_start).lt("entry_date", month_end)
            .execute().data
        )
    except Exception:
        rows = []
    used: set[int] = set()

    def _dir_ok(r: dict, tx_amount: int) -> bool:
        form = r.get("form") or ""
        if form in ("轉入", "存現"):
            return tx_amount > 0
        if form in ("轉出", "領現"):
            return tx_amount < 0
        return True

    def excluded(tx: dict) -> dict | None:
        raw = int(tx.get("amount") or 0)
        amt = abs(raw)
        tx_date = tx.get("transaction_date")
        avail = [r for r in rows
                 if id(r) not in used and _dir_ok(r, raw)]
        # 1. 精準 (日期+金額)
        for r in avail:
            if r["entry_date"] == tx_date and int(r["amount"] or 0) == amt:
                used.add(id(r))
                return r
        # 2. 金額唯一（容日期差）
        cands = [r for r in avail if int(r["amount"] or 0) == amt]
        if len(cands) == 1:
            used.add(id(cands[0]))
            return cands[0]
        # 3. 同日 + 手續費容差
        cands = [
            r for r in avail
            if r["entry_date"] == tx_date
            and abs(int(r["amount"] or 0) - amt) <= PRIVATE_FEE_TOLERANCE
        ]
        if len(cands) == 1:
            used.add(id(cands[0]))
            return cands[0]
        return None

    def unmatched() -> list[dict]:
        return [r for r in rows if id(r) not in used]

    excluded.unmatched = unmatched
    return excluded


def _cash_ann_amounts(ann: dict) -> tuple[int, int]:
    """回傳 (記帳收入 gross, 現金給薪扣除)。舊式備註 gross=amount、扣除=0。"""
    gross = int(ann.get("gross_amount") or 0)
    deduct = int(ann.get("cash_salary_deduction") or 0)
    if gross <= 0:
        gross, deduct = int(ann.get("amount") or 0), 0
    return gross, deduct


# ============================================================================
# 澤沛 — 全記
# ============================================================================


def calculate_zepei_monthly(sb, service_month: str, clinic_id: int) -> ZepeiMonthly:
    m = ZepeiMonthly(service_month=service_month)
    next_month = _next_month(service_month)
    prev_m = _prev_month(service_month)

    # ─── 玉山健保戶：每筆都記 ───
    esun_id = _get_bank_account_id(sb, clinic_id, "健保戶")
    if esun_id:
        is_private = _make_private_excluder(
            sb, "澤沛玉山", service_month, next_month,
        )
        for tx in _fetch_bank_transactions(sb, esun_id, service_month):
            amt = tx["amount"]
            item = _bank_item(tx, attribution_month=service_month)
            hit = is_private(tx)
            if hit is not None:
                item["amount"] = abs(item["amount"])
                item["direction"] = "入" if amt > 0 else "出"
                item["private_note"] = hit.get("description") or ""
                m.private_excluded_items.append(item)
                continue
            if amt > 0:
                m.esun_inflow_items.append(item)
            elif amt < 0:
                item["amount"] = -amt
                m.esun_outflow_items.append(item)
        m.private_unmatched_items.extend(
            {**r, "account": "澤沛玉山"} for r in is_private.unmatched()
        )

    # ─── 中信進出戶：每筆都記，出帳時標註 settle_kind ───
    ctbc_id = _get_bank_account_id(sb, clinic_id, "進出戶")
    if ctbc_id:
        # 股東注資（manual_annotation category=capital_injection / 澤沛中信）：
        # 實際入帳但非經營收入，與「月度損益分析」一致從收入排除。
        cap = (
            sb.table("manual_annotation")
            .select("entry_date, amount")
            .eq("category", "capital_injection").eq("account", "澤沛中信")
            .gte("entry_date", service_month).lt("entry_date", next_month)
            .execute().data
        )
        cap_keys = {(r["entry_date"], int(r["amount"] or 0)) for r in cap}

        # v13 現金收入備註（罐頭「澤沛現金收入」）：存現 tx 配對後
        # 收入改記 gross、給薪扣除記隱形支出（淨額 = 實際存入不變）
        ann_cash = (
            _fetch_cash_ann(sb, "澤沛中信", service_month, next_month,
                            clinic_id=clinic_id)
            + _fetch_cash_ann(sb, "澤沛中信", service_month, next_month,
                              clinic_id=None)
        )
        ann_by_date_amt = {
            (r["entry_date"], int(r["amount"] or 0)): r for r in ann_cash
        }
        ann_by_amt: dict[int, list] = {}
        for r in ann_cash:
            ann_by_amt.setdefault(int(r["amount"] or 0), []).append(r)

        is_private_ctbc = _make_private_excluder(
            sb, "澤沛中信", service_month, next_month,
        )
        for tx in _fetch_bank_transactions(sb, ctbc_id, service_month):
            amt = tx["amount"]
            note = tx.get("note") or ""
            kind = _zepei_settle_kind(note) if amt < 0 else None
            attr = prev_m if kind else service_month
            item = _bank_item(tx, attribution_month=attr, settle_kind=kind)
            hit = is_private_ctbc(tx)
            if hit is not None:
                item["amount"] = abs(item["amount"])
                item["direction"] = "入" if amt > 0 else "出"
                item["private_note"] = hit.get("description") or ""
                m.private_excluded_items.append(item)
                continue
            if amt > 0:
                if (tx.get("transaction_date"), int(amt)) in cap_keys:
                    continue  # 股東注資排除（不計入收入）
                summary = tx.get("summary") or ""
                channel = tx.get("channel") or ""
                if "現金" in summary or "存款機" in channel:
                    ann = ann_by_date_amt.get(
                        (tx.get("transaction_date"), int(amt))
                    )
                    if ann is None:
                        cands = ann_by_amt.get(int(amt), [])
                        if len(cands) == 1:
                            ann = cands[0]
                    if ann is not None:
                        gross, deduct = _cash_ann_amounts(ann)
                        ann_attr = _extract_attr_month_from_desc(
                            ann.get("description") or "", fallback=prev_m,
                        )
                        if gross != int(amt):
                            item["amount"] = gross
                            item["deposit_amount"] = int(amt)
                            item["cash_salary"] = deduct
                        item["attribution_month"] = ann_attr
                        if deduct > 0:
                            m.cash_salary_pay_items.append({
                                "transaction_date": tx.get("transaction_date"),
                                "description": (
                                    "醫師薪資現金給付"
                                    f"（{ann.get('description') or ''}）"
                                ),
                                "amount": deduct,
                                "attribution_month": ann_attr,
                            })
                m.ctbc_inflow_items.append(item)
            elif amt < 0:
                item["amount"] = -amt
                m.ctbc_outflow_items.append(item)
        m.private_unmatched_items.extend(
            {**r, "account": "澤沛中信"} for r in is_private_ctbc.unmatched()
        )

    # ─── 手 KEY x10 ───
    me_in = (
        sb.table("manual_entry")
        .select("entry_date, description, amount")
        .eq("clinic_id", clinic_id).eq("direction", "income")
        .gte("entry_date", service_month).lt("entry_date", next_month)
        .execute().data
    )
    for r in me_in:
        m.x10_income_items.append({
            "entry_date": r.get("entry_date"),
            "description": r.get("description") or "",
            "amount": r.get("amount") or 0,
            "attribution_month": service_month,
        })
    me_ex = (
        sb.table("manual_entry")
        .select("entry_date, description, amount")
        .eq("clinic_id", clinic_id).eq("direction", "expense")
        .gte("entry_date", service_month).lt("entry_date", next_month)
        .execute().data
    )
    for r in me_ex:
        m.x10_expense_items.append({
            "entry_date": r.get("entry_date"),
            "description": r.get("description") or "",
            "amount": r.get("amount") or 0,
            "attribution_month": service_month,
        })

    # ─── x5 現金結算「前月」逐筆明細（僅供對帳，不入合計）───
    # N 月中信 x5 settle = 結算 N-1 月的澤沛現金支出；
    # 明細來自澤沛現金支出檔上傳的 cash_expense（accrual_month = N-1）。
    cash_detail = (
        sb.table("cash_expense")
        .select("expense_date, description, amount")
        .eq("clinic_id", clinic_id).eq("accrual_month", prev_m)
        .order("expense_date")
        .execute().data
    )
    for r in cash_detail:
        m.x5_detail_items.append({
            "expense_date": r.get("expense_date"),
            "description": r.get("description") or "",
            "amount": r.get("amount") or 0,
            "attribution_month": prev_m,
        })

    return m


# ============================================================================
# 澤豐 — 玉山逐筆（排除）+ 中信只抓 x6/x8 + 隱形 x3/x9/x12/x13 + 手 KEY x10
# ============================================================================


def calculate_zefeng_monthly(
    sb, service_month: str, clinic_id: int, zepei_clinic_id: int,
) -> ZefengMonthly:
    m = ZefengMonthly(service_month=service_month)
    next_month = _next_month(service_month)
    prev_m = _prev_month(service_month)

    # ─── 玉山健保戶：逐筆，排除 周院長個人帳 + 澤豐中信內部移轉 ───
    # 排除清單從 system_settings.zhou_personal_accounts 讀取（含 澤豐中信末段 137540125004）
    zhou_accounts = _read_zhou_accounts(sb)
    esun_id = _get_bank_account_id(sb, clinic_id, "健保戶")
    if esun_id:
        # 🔴 院長私人帳務（manual_annotation category='director_personal'）
        # 手 KEY 標記的私人進出 → 收入/支出都排除
        is_private = _make_private_excluder(
            sb, "澤豐玉山", service_month, next_month,
        )
        for tx in _fetch_bank_transactions(sb, esun_id, service_month):
            amt = tx["amount"]
            cp = tx.get("counterparty") or ""
            # 雙向（inflow/outflow 都排）：對方含 zhou_personal_accounts 任一末段
            # 或舊式 _is_zefeng_ctbc_internal 為兼容
            if (_is_internal_account(cp, zhou_accounts)
                    or _is_zefeng_ctbc_internal(cp)):
                continue
            item = _bank_item(tx, attribution_month=service_month)
            hit = is_private(tx)
            if hit is not None:
                item["amount"] = abs(item["amount"])
                item["direction"] = "入" if amt > 0 else "出"
                item["private_note"] = hit.get("description") or ""
                m.private_excluded_items.append(item)
                continue
            if amt > 0:
                m.esun_inflow_items.append(item)
            elif amt < 0:
                item["amount"] = -amt
                m.esun_outflow_items.append(item)
        m.private_unmatched_items.extend(
            {**r, "account": "澤豐玉山"} for r in is_private.unmatched()
        )

    # ─── 中信進出戶（混戶）：只抓 x6 / x8 ───
    ctbc_id = _get_bank_account_id(sb, clinic_id, "進出戶")
    if ctbc_id:
        # 月初餘額（前月最後 balance；資訊用）
        first = (
            sb.table("bank_transactions").select("balance, transaction_date")
            .eq("account_id", ctbc_id)
            .lt("transaction_date", service_month)
            .order("transaction_date", desc=True).order("id", desc=True)
            .limit(1).execute().data
        )
        if first:
            m.x1_prev_balance = first[0].get("balance") or 0

        # 預先抓 manual_annotation：判斷哪些入帳是診所現金收入（x8）
        # 規則：scope=診所 + form ∈ {存現, 轉入} + account=澤豐&個人中信
        #  ・「存現」= 經由存款機/櫃台直接存進去
        #  ・「轉入」= 從別的帳戶轉進這個帳戶（如周院長個人戶轉入做為現金存款）
        # 比對 (entry_date, amount) 優先；同月份 amount 唯一時也接受 (退路)
        # 抓 clinic_id=澤豐 與 clinic_id 是 NULL 的兩種，避免院長補 KEY 沒選診所被漏抓
        ann_cash = (
            _fetch_cash_ann(sb, "澤豐&個人中信", service_month, next_month,
                            clinic_id=clinic_id)
            + _fetch_cash_ann(sb, "澤豐&個人中信", service_month, next_month,
                              clinic_id=None)
        )
        # 兩個比對 map：精準 (date, amount) 與寬鬆 amount-only
        ann_by_date_amt: dict = {
            (r["entry_date"], int(r["amount"] or 0)): r for r in ann_cash
        }
        ann_by_amt: dict = {}
        for r in ann_cash:
            ann_by_amt.setdefault(int(r["amount"] or 0), []).append(r)

        for tx in _fetch_bank_transactions(sb, ctbc_id, service_month):
            amt = tx["amount"]
            if amt <= 0:
                continue
            note = tx.get("note") or ""
            channel = tx.get("channel") or ""
            summary = tx.get("summary") or ""

            # x6 / x5 / x7 — 用 note 標籤辨識（澤沛主動標記，足以唯一）
            note_n = _normalize(note)
            kind = _zepei_settle_kind(note_n)
            if kind == "x6_fengpei":
                m.x6_fengpei_settle += amt
                m.x6_items.append(_bank_item(
                    tx, attribution_month=prev_m, settle_kind=kind,
                ))
                continue
            if kind in ("x5_cash", "x7_contract"):
                # 屬周院長個人，澤豐不記（即使物理上入帳）
                continue

            # x8 澤豐現金入帳：必須有 manual_annotation 對應才認列
            # （澤豐&個人中信戶混了個人存款，無法靠摘要判斷主體）
            if "現金" in summary or "存款機" in channel:
                tx_date = tx.get("transaction_date")
                amt_int = int(amt)
                # 1. 精準匹配 (date, amount)
                ann = ann_by_date_amt.get((tx_date, amt_int))
                # 2. 退路:同月份 amount 唯一時也接受(包容 entry_date 跟 transaction_date 差幾天)
                if ann is None:
                    candidates = ann_by_amt.get(amt_int, [])
                    if len(candidates) == 1:
                        ann = candidates[0]
                if ann is None:
                    # 視為個人存款,不認列;但記到 unmatched 供 UI 診斷顯示
                    m.x8_unmatched_items.append(_bank_item(
                        tx, attribution_month=None,
                    ))
                    continue
                attr = _extract_attr_month_from_desc(
                    ann.get("description") or "", fallback=prev_m,
                )
                # v13：備註帶記帳總額 → 收入記 gross、給薪扣除記 x14 隱形支出
                # （淨額 = 實際存入 = tx 金額，總帳不變）
                gross, deduct = _cash_ann_amounts(ann)
                item = _bank_item(tx, attribution_month=attr)
                if gross != int(amt):
                    item["amount"] = gross
                    item["deposit_amount"] = int(amt)
                    item["cash_salary"] = deduct
                m.x8_zefeng_cash_revenue += gross
                m.x8_items.append(item)
                if deduct > 0:
                    m.x14_cash_salary_pay += deduct
                    m.x14_items.append({
                        "transaction_date": tx.get("transaction_date"),
                        "description": (
                            f"醫師薪資現金給付（{ann.get('description') or ''}）"
                        ),
                        "amount": deduct,
                        "attribution_month": attr,
                    })
            # 其他入帳（玉山轉入、個人款項等）一律不記

        # 月末餘額
        last = (
            sb.table("bank_transactions").select("balance, transaction_date")
            .eq("account_id", ctbc_id)
            .gte("transaction_date", service_month)
            .lt("transaction_date", next_month)
            .order("transaction_date", desc=True).order("id", desc=True)
            .limit(1).execute().data
        )
        if last:
            m.x11_current_balance = last[0].get("balance") or 0

    # ─── 隱形支出 ───
    # x3 澤豐現金支出（排除支票，由 cash_expense 表負責）
    cash_zf = (
        sb.table("cash_expense")
        .select("expense_date, description, amount, accrual_month")
        .eq("clinic_id", clinic_id).eq("accrual_month", service_month)
        .execute().data
    )
    for r in cash_zf:
        amt = r.get("amount") or 0
        m.x3_zefeng_cash_expense += amt
        m.x3_items.append({
            "expense_date": r.get("expense_date"),
            "description": r.get("description") or "",
            "amount": amt,
            "attribution_month": service_month,
        })

    # x12 澤豐合約支出
    contract_zf = (
        sb.table("contract_expense")
        .select("service_month, vendor, amount, note")
        .eq("clinic_id", clinic_id).eq("service_month", service_month)
        .execute().data
    )
    for r in contract_zf:
        # int(round(...)) 防 excel 浮點誤差（73963.0 可能被存成 73962.99...）
        amt = int(round(float(r.get("amount") or 0)))
        m.x12_zefeng_contract_expense += amt
        m.x12_items.append({
            "service_month": r.get("service_month"),
            "vendor": r.get("vendor") or "",
            "note": r.get("note") or "",
            "amount": amt,
            "attribution_month": service_month,
        })

    # x9 編制外人力（謝松坊）
    # service_month = 11503 → 11503 實帳支付的薪水 = 11502 服務月薪資
    offsite_prev = (
        sb.table("staff_salary_summary")
        .select("employee_label, gross_salary, service_month")
        .eq("clinic_id", clinic_id).eq("service_month", prev_m)
        .execute().data
    )
    for r in offsite_prev:
        if "謝松坊" in (r.get("employee_label") or ""):
            amt = r.get("gross_salary") or 0
            m.x9_offsite_staff_pay += amt
            m.x9_items.append({
                "employee_label": r.get("employee_label"),
                "amount": amt,
                "service_month": r.get("service_month"),
                "attribution_month": prev_m,
            })

    # x13 周明毅院長薪資（兩院總和）
    # service_month = 11503 → 11503 實帳支付的薪水 = 11502 服務月薪資
    zhou_resp = sb.table("doctors").select("id").eq("name", "周明毅").execute().data
    if zhou_resp:
        zhou_id = zhou_resp[0]["id"]
        zhou_sal = (
            sb.table("doctor_salary_monthly")
            .select("total_salary, service_month")
            .eq("doctor_id", zhou_id)
            .eq("service_month", prev_m)
            .execute().data
        )
        for r in zhou_sal:
            amt = r.get("total_salary") or 0
            m.x13_zhou_doctor_salary += amt
            m.x13_items.append({
                "amount": amt,
                "service_month": r.get("service_month"),
                "attribution_month": prev_m,
            })

    # ─── 手 KEY x10 ───
    me_in = (
        sb.table("manual_entry")
        .select("entry_date, description, amount")
        .eq("clinic_id", clinic_id).eq("direction", "income")
        .gte("entry_date", service_month).lt("entry_date", next_month)
        .execute().data
    )
    for r in me_in:
        m.x10_income_items.append({
            "entry_date": r.get("entry_date"),
            "description": r.get("description") or "",
            "amount": r.get("amount") or 0,
            "attribution_month": service_month,
        })
    me_ex = (
        sb.table("manual_entry")
        .select("entry_date, description, amount")
        .eq("clinic_id", clinic_id).eq("direction", "expense")
        .gte("entry_date", service_month).lt("entry_date", next_month)
        .execute().data
    )
    for r in me_ex:
        m.x10_expense_items.append({
            "entry_date": r.get("entry_date"),
            "description": r.get("description") or "",
            "amount": r.get("amount") or 0,
            "attribution_month": service_month,
        })

    return m


def calculate_check_expense_month(sb, service_month: str) -> CheckExpenseMonth:
    """計算單月支票支出（兩家共用，獨立項目）"""
    rows = (
        sb.table("check_expense")
        .select("vendor, amount, bank, note")
        .eq("issue_month", service_month)
        .execute().data
    )
    m = CheckExpenseMonth(service_month=service_month)
    for r in rows:
        amt = r.get("amount") or 0
        m.total += amt
        v = r.get("vendor") or "其他"
        b = r.get("bank") or "未知"
        m.by_vendor[v] = m.by_vendor.get(v, 0) + amt
        m.by_bank[b] = m.by_bank.get(b, 0) + amt
        m.raw_items.append(r)
    return m


# ============================================================================
# 高層 API
# ============================================================================


def calculate_both_clinics(sb, service_month: str):
    """一次算澤豐 + 澤沛"""
    clinics = sb.table("clinics").select("id, short_name").execute().data
    fz = next(c for c in clinics if c["short_name"] == "澤豐")
    fp = next(c for c in clinics if c["short_name"] == "澤沛")
    pl_fz = calculate_zefeng_monthly(sb, service_month, fz["id"], fp["id"])
    pl_fp = calculate_zepei_monthly(sb, service_month, fp["id"])
    return pl_fz, pl_fp


MIN_SERVICE_MONTH = "2026-01-01"


def list_available_months(sb) -> list[str]:
    """掃 bank_transactions 找有資料的月份（過濾掉 < 2026-01）"""
    months: set[str] = set()
    try:
        rows = sb.table("bank_transactions").select("transaction_date").execute().data
        for r in rows:
            d = r.get("transaction_date")
            if d:
                months.add(d[:7] + "-01")
    except Exception:
        pass
    return sorted(
        (m for m in months if m >= MIN_SERVICE_MONTH),
        reverse=True,
    )
