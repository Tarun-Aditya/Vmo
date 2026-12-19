"""GraphQL API: one endpoint, /api/graphql, over the same data and the same write operations as the REST API.

What GraphQL adds over REST here: a client asks for a contract and everything linked to it (its clauses, the values extracted with their source
clause, obligations, failed checks, effective terms after amendments, its renewal deadline, its schedules and their terms) in one request, and gets
only the fields it asked for. The REST API stays as it is; both read the same tables and views.

Rules, the same as REST:
* Access: the access middleware treats /api/graphql as a read (any signed-in viewer when AUTH_MODE=on). A property-limited account is narrowed to its
  property in every resolver: the contracts it can see are scope.contract_ids(property), and everything hangs off those contracts.
* Writes: the mutations call the same functions as the REST endpoints and need the same role (reviewer to correct a field, record a renewal
  decision or update an obligation; admin to add documents or run the pipeline); a property manager may record decisions and update
  obligations for its own property only, as with REST. Every mutation, refused or not, is written to the audit log.
* Size: queries deeper than MAX_DEPTH, with more than MAX_TOKENS tokens or MAX_ALIASES aliases are refused before they run, and every list returns at
  most MAX_ROWS items.
* Speed: related rows (clauses, fields, obligations, ...) are loaded for every contract in the response at once, one query per relation, not one
  query per contract.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from decimal import Decimal
from typing import Optional

import strawberry
from fastapi import HTTPException, Request
from graphql import GraphQLError
from sqlalchemy import text
from strawberry.extensions import MaxAliasesLimiter, MaxTokensLimiter, QueryDepthLimiter
from strawberry.fastapi import BaseContext, GraphQLRouter
from strawberry.types import Info

from app import auth, scope
from app.db import SessionLocal

MAX_ROWS = 200
MAX_DEPTH = 8
MAX_TOKENS = 2000
MAX_ALIASES = 15

CONTRACT_COLS = """id, title, vendor, type, category, property, status, parent_id, effective_date, expiry_date, notice_period_days, auto_renew,
annual_value, total_value, currency, payment_terms_days, liability_cap_multiple, liability_cap_text, termination_for_convenience, governing_law,
processes_personal_data, has_dpa, customer_signatory, customer_signed_date, supplier_signatory, supplier_signed_date, fully_executed,
source_path, ingested_at, overrides"""

# The terms an amendment can change, as named in v_effective_terms (each has a <term>_source column: the id of the document that set it).
EFFECTIVE_TERMS = ["expiry_date", "notice_period_days", "auto_renew", "annual_value", "total_value", "payment_terms_days",
                   "liability_cap_multiple", "liability_cap_text", "termination_for_convenience", "governing_law"]


def _num(v) -> Optional[float]:
    return float(v) if isinstance(v, Decimal) else v


def _limit(n: Optional[int], default: int = 50) -> int:
    return max(1, min(int(n or default), MAX_ROWS))


# ------------------------------------------------------------------ request context: one database session, the caller's property, batch caches
class Context(BaseContext):
    def __init__(self, request: Request) -> None:
        super().__init__()
        user = getattr(request.state, "user", None)
        self.user = user
        self.ip = request.client.host if request.client else None
        self.property: Optional[str] = (user or {}).get("property") or None
        self._session = None
        self._allowed: Optional[set[int]] = None
        self.seen: set[int] = set()                  # every contract id put in this response so far: relation batches load for all of them
        self.cache: dict[str, dict[int, list[dict]]] = defaultdict(dict)
        self.wanted_clauses: set[int] = set()       # source clause ids of the fields in this response: loaded together on first use
        self.clauses_by_id: dict[int, Optional[dict]] = {}

    @property
    def s(self):
        if self._session is None:
            self._session = SessionLocal()
        return self._session

    def close(self) -> None:
        if self._session is not None:
            self._session.close()

    def rows(self, sql: str, **params) -> list[dict]:
        return [dict(r) for r in self.s.execute(text(sql), params).mappings()]

    def allowed(self) -> Optional[set[int]]:
        """The contract ids this caller may see: None means all (no property limit)."""
        if self.property and self._allowed is None:
            self._allowed = set(scope.contract_ids(self.s, self.property))
        return self._allowed if self.property else None

    def may_see(self, cid: Optional[int]) -> bool:
        a = self.allowed()
        return cid is not None and (a is None or cid in a)

    def batch(self, name: str, sql: str, cid: int) -> list[dict]:
        """Rows of one relation for contract `cid`, loading the relation for every contract seen in this response that is not cached yet.
        `sql` selects rows with a contract_id column and filters on `contract_id = ANY(:ids)`."""
        cache = self.cache[name]
        if cid not in cache:
            ids = sorted((self.seen | {cid}) - cache.keys())
            for i in ids:
                cache[i] = []
            for r in self.rows(sql, ids=ids):
                cache[r["contract_id"]].append(r)
        return cache[cid]


def get_context(request: Request):
    ctx = Context(request)
    try:
        yield ctx
    finally:
        ctx.close()


def _ctx(info: Info) -> Context:
    return info.context


# ------------------------------------------------------------------ types
@strawberry.type(description="A clause of a document: its type from the key-clause library, its text and the page it is on.")
class Clause:
    id: int
    contract_id: int
    type: str
    heading: Optional[str]
    text: str
    page: Optional[int]


@strawberry.type(description="A field the pipeline extracted from a document, with its confidence and the clause and page it came from.")
class ExtractedField:
    field: str
    value: Optional[str]
    confidence: Optional[float]
    page: Optional[int]
    corrected: bool
    source_clause_id: Optional[int]

    @strawberry.field(description="The clause the value was read from, if it came from one clause.")
    def source_clause(self, info: Info) -> Optional[Clause]:
        if self.source_clause_id is None:
            return None
        c = _ctx(info)
        if self.source_clause_id not in c.clauses_by_id:
            ids = sorted((c.wanted_clauses | {self.source_clause_id}) - c.clauses_by_id.keys())
            c.clauses_by_id.update({i: None for i in ids})
            for r in c.rows("SELECT id, contract_id, clause_type AS type, heading, text, page FROM clauses WHERE id = ANY(:ids)", ids=ids):
                c.clauses_by_id[r["id"]] = r
        r = c.clauses_by_id[self.source_clause_id]
        return Clause(**r) if r else None


@strawberry.type(description="A configurable value or limit read from a clause (Admin → Values), such as a response time or insurance cover.")
class ExtractedValue:
    metric_key: str
    metric: Optional[str]
    unit: Optional[str]
    value_num: Optional[float]
    value_text: Optional[str]
    page: Optional[int]


@strawberry.type(description="The result of one checklist rule for one document.")
class CheckResult:
    rule_key: str
    rule: Optional[str]
    result: str
    severity: Optional[str]
    actual: Optional[str]
    expected: Optional[str]
    page: Optional[int]


@strawberry.type(description="A duty under a contract: what, who, when, and its status.")
class Obligation:
    id: int
    contract_id: int
    kind: Optional[str]
    party: Optional[str]
    title: str
    detail: Optional[str]
    due_date: Optional[dt.date]
    frequency: Optional[str]
    target_value: Optional[float]
    target_unit: Optional[str]
    status: Optional[str]
    days_left: Optional[int]

    @strawberry.field
    def contract(self, info: Info) -> Optional[Contract]:
        return _contract(_ctx(info), self.contract_id)


@strawberry.type(description="A current term after amendments, and the document it comes from.")
class EffectiveTerm:
    term: str
    value: Optional[str]
    source_contract_id: int
    from_amendment: bool

    @strawberry.field(description="The document that sets this value (the contract itself, or an amendment).")
    def source_contract(self, info: Info) -> Optional[Contract]:
        return _contract(_ctx(info), self.source_contract_id)


@strawberry.type(description="When a contract must be acted on: expiry minus the notice period.")
class Renewal:
    contract_id: int
    expiry_date: Optional[dt.date]
    notice_period_days: Optional[int]
    auto_renew: bool
    notice_deadline: Optional[dt.date]
    days_left: Optional[int]
    notice_days_left: Optional[int]
    bucket: Optional[str]
    annual_value: Optional[float]

    @strawberry.field
    def contract(self, info: Info) -> Optional[Contract]:
        return _contract(_ctx(info), self.contract_id)


@strawberry.type(description="An invoice matched to a contract.")
class Invoice:
    invoice_id: int
    vendor: Optional[str]
    contract_id: Optional[int]
    invoice_no: Optional[str]
    invoice_date: Optional[dt.date]
    amount: Optional[float]
    due_date: Optional[dt.date]
    paid_date: Optional[dt.date]
    days_paid_late: Optional[int]
    description: Optional[str]


@strawberry.type(description="A contract, schedule, amendment, NDA, DPA or draft: one document read by the pipeline.")
class Contract:
    id: int
    title: str
    vendor: str
    type: str
    category: Optional[str]
    property: Optional[str]
    status: str
    effective_date: Optional[dt.date]
    expiry_date: Optional[dt.date]
    notice_period_days: Optional[int]
    auto_renew: bool
    annual_value: Optional[float]
    total_value: Optional[float]
    currency: str
    payment_terms_days: Optional[int]
    liability_cap_multiple: Optional[float]
    liability_cap_text: Optional[str]
    termination_for_convenience: Optional[bool]
    governing_law: Optional[str]
    processes_personal_data: bool
    has_dpa: bool
    customer_signatory: Optional[str]
    customer_signed_date: Optional[dt.date]
    supplier_signatory: Optional[str]
    supplier_signed_date: Optional[dt.date]
    fully_executed: bool
    source_path: Optional[str]
    ingested_at: Optional[dt.datetime]
    overrides: list[str] = strawberry.field(description="For an amendment: the terms it changes in its parent agreement.")
    parent_id: Optional[int] = None

    @strawberry.field(description="The agreement this document sits under (a schedule's master agreement, an amendment's agreement).")
    def parent(self, info: Info) -> Optional[Contract]:
        return _contract(_ctx(info), self.parent_id) if self.parent_id else None

    @strawberry.field(description="Documents under this one: schedules, amendments, NDAs and DPAs. Optionally only one type.")
    def children(self, info: Info, type: Optional[str] = None) -> list[Contract]:
        c = _ctx(info)
        rows = c.batch("children", f"SELECT parent_id AS contract_id, {CONTRACT_COLS} FROM contracts WHERE parent_id = ANY(:ids) ORDER BY effective_date, id", self.id)
        return [_make(c, r) for r in rows if c.may_see(r["id"]) and (type is None or r["type"] == type)]

    @strawberry.field(description="The document's clauses in page order. Optionally only one clause type.")
    def clauses(self, info: Info, type: Optional[str] = None) -> list[Clause]:
        rows = _ctx(info).batch("clauses", "SELECT id, contract_id, clause_type AS type, heading, text, page FROM clauses "
                                           "WHERE contract_id = ANY(:ids) AND text <> '' ORDER BY page, id", self.id)
        return [Clause(**r) for r in rows if type is None or r["type"] == type]

    @strawberry.field(description="Every extracted field with its confidence, page and source clause.")
    def fields(self, info: Info) -> list[ExtractedField]:
        rows = _ctx(info).batch("fields", "SELECT contract_id, field, value, confidence, source_page AS page, corrected, source_clause_id "
                                          "FROM field_extractions WHERE contract_id = ANY(:ids) ORDER BY id", self.id)
        _ctx(info).wanted_clauses.update(r["source_clause_id"] for rs in _ctx(info).cache["fields"].values() for r in rs if r["source_clause_id"])
        return [ExtractedField(field=r["field"], value=r["value"], confidence=_num(r["confidence"]), page=r["page"], corrected=bool(r["corrected"]),
                               source_clause_id=r["source_clause_id"]) for r in rows]

    @strawberry.field(name="values", description="Configured values and limits read from the clauses.")
    def extracted_values(self, info: Info) -> list[ExtractedValue]:
        rows = _ctx(info).batch("values", "SELECT contract_id, metric_key, metric, unit, value_num, value_text, page FROM v_values "
                                          "WHERE contract_id = ANY(:ids) ORDER BY metric_key", self.id)
        return [ExtractedValue(metric_key=r["metric_key"], metric=r["metric"], unit=r["unit"], value_num=_num(r["value_num"]),
                               value_text=r["value_text"], page=r["page"]) for r in rows]

    @strawberry.field(description="Checklist results. `result` filters: pass, fail or na.")
    def checks(self, info: Info, result: Optional[str] = None) -> list[CheckResult]:
        rows = _ctx(info).batch("checks", "SELECT contract_id, rule_key, rule, result, severity, actual, expected, page FROM v_checks "
                                          "WHERE contract_id = ANY(:ids) ORDER BY array_position(ARRAY['critical','high','medium','low'], severity), rule",
                                self.id)
        return [CheckResult(**{k: v for k, v in r.items() if k != "contract_id"}) for r in rows if result is None or r["result"] == result]

    @strawberry.field(description="The contract's obligations.")
    def obligations(self, info: Info) -> list[Obligation]:
        rows = _ctx(info).batch("obligations", _OBLIGATION_SQL + " WHERE contract_id = ANY(:ids) ORDER BY due_date NULLS LAST, obligation_id", self.id)
        return [_obligation(r) for r in rows]

    @strawberry.field(description="Current terms after amendments, each with the document it comes from. Empty for amendments and drafts.")
    def effective_terms(self, info: Info) -> list[EffectiveTerm]:
        cols = ", ".join(f"{t}, {t}_source" for t in EFFECTIVE_TERMS)
        rows = _ctx(info).batch("effective", f"SELECT contract_id, {cols} FROM v_effective_terms WHERE contract_id = ANY(:ids)", self.id)
        if not rows:
            return []
        r = rows[0]
        return [EffectiveTerm(term=t, value=None if r[t] is None else str(_num(r[t])), source_contract_id=r[f"{t}_source"],
                              from_amendment=r[f"{t}_source"] != self.id) for t in EFFECTIVE_TERMS]

    @strawberry.field(description="The renewal deadline: expiry minus notice, days left and bucket. None for amendments and drafts.")
    def renewal(self, info: Info) -> Optional[Renewal]:
        rows = _ctx(info).batch("renewal", _RENEWAL_SQL + " WHERE contract_id = ANY(:ids)", self.id)
        return _renewal(rows[0]) if rows else None

    @strawberry.field(description="Invoices billed against this contract.")
    def invoices(self, info: Info) -> list[Invoice]:
        rows = _ctx(info).batch("invoices", _INVOICE_SQL + " WHERE contract_id = ANY(:ids) ORDER BY invoice_date DESC", self.id)
        return [_invoice(r) for r in rows]


@strawberry.type(description="A contract's place at a property: the basis (named, group agreement, ...) and the share of its yearly value.")
class PropertyContract:
    basis: Optional[str]
    share: Optional[float]
    annual_value: Optional[float]
    contract_id: int

    @strawberry.field
    def contract(self, info: Info) -> Optional[Contract]:
        return _contract(_ctx(info), self.contract_id)


@strawberry.type(description="A property (hotel or site).")
class Property:
    id: int
    name: str
    city: Optional[str]
    country: Optional[str]
    kind: Optional[str]
    rooms: Optional[int]

    @strawberry.field(description="Every contract that applies at this property, including its share of group agreements.")
    def contracts(self, info: Info) -> list[PropertyContract]:
        c = _ctx(info)
        rows = c.rows("SELECT contract_id, basis, share, contract_annual_value FROM v_property_contracts WHERE property_id = :p ORDER BY contract_id", p=self.id)
        return [PropertyContract(basis=r["basis"], share=_num(r["share"]), annual_value=_num(r["contract_annual_value"]), contract_id=r["contract_id"])
                for r in rows if c.may_see(r["contract_id"])]


@strawberry.type(description="A vendor's risk scorecard (0 to 100, higher is riskier) and its components.")
class VendorRisk:
    score: Optional[float]
    tier: Optional[str]
    contract_risk: Optional[float]
    renewal_exposure: Optional[float]
    performance: Optional[float]
    spend_compliance: Optional[float]
    concentration: Optional[float]


@strawberry.type(description="A vendor and its contracts.")
class Vendor:
    name: str

    @strawberry.field
    def contracts(self, info: Info) -> list[Contract]:
        c = _ctx(info)
        rows = c.rows(f"SELECT {CONTRACT_COLS} FROM contracts WHERE vendor = :v ORDER BY effective_date, id", v=self.name)
        return [_make(c, r) for r in rows if c.may_see(r["id"])]

    @strawberry.field
    def risk(self, info: Info) -> Optional[VendorRisk]:
        r = _ctx(info).rows("SELECT score, tier, contract_risk, renewal_exposure, performance, spend_compliance, concentration "
                            "FROM v_vendor_scores WHERE vendor = :v", v=self.name)
        return VendorRisk(**{k: _num(v) if k != "tier" else v for k, v in r[0].items()}) if r else None


@strawberry.type(description="An alert raised by a rule.")
class Alert:
    id: int
    rule_key: Optional[str]
    title: str
    body: Optional[str]
    severity: Optional[str]
    status: Optional[str]
    vendor: Optional[str]
    contract_id: Optional[int]
    properties: list[str]
    created_at: Optional[dt.datetime]


# ------------------------------------------------------------------ row -> type
_OBLIGATION_SQL = ("SELECT obligation_id, contract_id, kind, party, obligation, detail, due_date, frequency, target_value, target_unit, status, days_left "
                   "FROM v_obligations")
_RENEWAL_SQL = ("SELECT contract_id, expiry_date, notice_period_days, auto_renew, notice_deadline, days_left, notice_days_left, bucket, annual_value "
                "FROM v_renewals")
_INVOICE_SQL = ("SELECT invoice_id, vendor, contract_id, invoice_no, invoice_date, amount, due_date, paid_date, days_paid_late, description "
                "FROM v_invoices")


def _make(c: Context, r: dict) -> Contract:
    c.seen.add(r["id"])
    return Contract(**{k: _num(v) for k, v in r.items() if k != "contract_id" or "id" not in r} | {"overrides": list(r.get("overrides") or [])})


def _contract(c: Context, cid: Optional[int]) -> Optional[Contract]:
    if not c.may_see(cid):
        return None
    rows = c.batch("contract", f"SELECT id AS contract_id, {CONTRACT_COLS} FROM contracts WHERE id = ANY(:ids)", cid)
    return _make(c, {k: v for k, v in rows[0].items() if k != "contract_id"}) if rows else None


def _obligation(r: dict) -> Obligation:
    return Obligation(id=r["obligation_id"], contract_id=r["contract_id"], kind=r["kind"], party=r["party"], title=r["obligation"], detail=r["detail"],
                      due_date=r["due_date"], frequency=r["frequency"], target_value=_num(r["target_value"]), target_unit=r["target_unit"],
                      status=r["status"], days_left=r["days_left"])


def _renewal(r: dict) -> Renewal:
    return Renewal(**{k: _num(v) for k, v in r.items()} | {"auto_renew": bool(r["auto_renew"])})


def _invoice(r: dict) -> Invoice:
    return Invoice(**{k: _num(v) for k, v in r.items()})


def _ids_clause(c: Context, col: str = "id") -> tuple[str, dict]:
    a = c.allowed()
    return (f" AND {col} = ANY(:allowed)", {"allowed": sorted(a)}) if a is not None else ("", {})


# ------------------------------------------------------------------ queries
@strawberry.type
class Query:
    @strawberry.field(description="Documents, newest effective date first. Filters combine; `search` matches title or vendor. At most 200 per page.")
    def contracts(self, info: Info, vendor: Optional[str] = None, type: Optional[str] = None, property: Optional[str] = None,
                  status: Optional[str] = None, search: Optional[str] = None, limit: Optional[int] = 50, offset: Optional[int] = 0) -> list[Contract]:
        c = _ctx(info)
        where, params = ["TRUE"], {}
        if vendor:
            where.append("vendor = :vendor"), params.update(vendor=vendor)
        if type:
            where.append("type = :type"), params.update(type=type)
        if status:
            where.append("status = :status"), params.update(status=status)
        if search:
            where.append("(title ILIKE :q OR vendor ILIKE :q)"), params.update(q=f"%{search}%")
        if property:
            if c.property and property != c.property:
                return []                          # a property-limited account sees its own property only
            where.append("id = ANY(:prop_ids)"), params.update(prop_ids=scope.contract_ids(c.s, property))
        extra, more = _ids_clause(c)
        rows = c.rows(f"SELECT {CONTRACT_COLS} FROM contracts WHERE {' AND '.join(where)}{extra} ORDER BY effective_date DESC NULLS LAST, id "
                      f"LIMIT :lim OFFSET :off", **params, **more, lim=_limit(limit), off=max(0, int(offset or 0)))
        return [_make(c, r) for r in rows]

    @strawberry.field(description="One document by id (None if it does not exist or the account cannot see it).")
    def contract(self, info: Info, id: int) -> Optional[Contract]:
        return _contract(_ctx(info), id)

    @strawberry.field(description="Renewal deadlines, soonest last day to act first. `bucket`: overdue, 30, 60, 90 or later.")
    def renewals(self, info: Info, bucket: Optional[str] = None, auto_renew_only: bool = False, limit: Optional[int] = 50) -> list[Renewal]:
        c = _ctx(info)
        where, params = ["TRUE"], {}
        if bucket:
            where.append("bucket = :b"), params.update(b=bucket)
        if auto_renew_only:
            where.append("auto_renew")
        extra, more = _ids_clause(c, "contract_id")
        rows = c.rows(f"{_RENEWAL_SQL} WHERE {' AND '.join(where)}{extra} ORDER BY notice_deadline NULLS LAST LIMIT :lim", **params, **more, lim=_limit(limit))
        return [_renewal(r) for r in rows]

    @strawberry.field(description="Obligations across contracts, earliest due first. `dueWithinDays` keeps those due within that many days (overdue included).")
    def obligations(self, info: Info, status: Optional[str] = None, kind: Optional[str] = None, due_within_days: Optional[int] = None,
                    limit: Optional[int] = 50) -> list[Obligation]:
        c = _ctx(info)
        where, params = ["TRUE"], {}
        if status:
            where.append("status = :st"), params.update(st=status)
        if kind:
            where.append("kind = :k"), params.update(k=kind)
        if due_within_days is not None:
            where.append("days_left <= :d"), params.update(d=due_within_days)
        extra, more = _ids_clause(c, "contract_id")
        rows = c.rows(f"{_OBLIGATION_SQL} WHERE {' AND '.join(where)}{extra} ORDER BY due_date NULLS LAST, obligation_id LIMIT :lim",
                      **params, **more, lim=_limit(limit))
        return [_obligation(r) for r in rows]

    @strawberry.field(description="Properties (hotels or sites). A property-limited account sees its own.")
    def properties(self, info: Info) -> list[Property]:
        c = _ctx(info)
        rows = c.rows("SELECT id, name, city, country, kind, rooms FROM properties" + (" WHERE name = :p" if c.property else "") + " ORDER BY name",
                      **({"p": c.property} if c.property else {}))
        return [Property(**r) for r in rows]

    @strawberry.field(description="Vendors with at least one contract the account can see.")
    def vendors(self, info: Info, search: Optional[str] = None, limit: Optional[int] = 100) -> list[Vendor]:
        c = _ctx(info)
        extra, more = _ids_clause(c)
        params = {"q": f"%{search}%"} if search else {}
        rows = c.rows(f"SELECT DISTINCT vendor FROM contracts WHERE TRUE{' AND vendor ILIKE :q' if search else ''}{extra} ORDER BY vendor LIMIT :lim",
                      **params, **more, lim=_limit(limit, 100))
        return [Vendor(name=r["vendor"]) for r in rows]

    @strawberry.field(description="Alerts, newest first. A property-limited account sees the alerts that concern its property.")
    def alerts(self, info: Info, status: Optional[str] = None, severity: Optional[str] = None, limit: Optional[int] = 50) -> list[Alert]:
        c = _ctx(info)
        where, params = ["TRUE"], {}
        if status:
            where.append("status = :st"), params.update(st=status)
        if severity:
            where.append("severity = :sev"), params.update(sev=severity)
        if c.property:
            where.append("(:p = ANY(properties) OR contract_id = ANY(:allowed))"), params.update(p=c.property, allowed=sorted(c.allowed() or []))
        rows = c.rows(f"SELECT id, rule_key, title, body, severity, status, vendor, contract_id, properties, created_at FROM alerts "
                      f"WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT :lim", **params, lim=_limit(limit))
        return [Alert(**{**r, "properties": list(r["properties"] or [])}) for r in rows]

    @strawberry.field(description="Invoices, newest first, optionally for one vendor or contract.")
    def invoices(self, info: Info, vendor: Optional[str] = None, contract_id: Optional[int] = None, limit: Optional[int] = 50) -> list[Invoice]:
        c = _ctx(info)
        where, params = ["TRUE"], {}
        if vendor:
            where.append("vendor = :v"), params.update(v=vendor)
        if contract_id is not None:
            where.append("contract_id = :c"), params.update(c=contract_id)
        extra, more = _ids_clause(c, "contract_id")
        rows = c.rows(f"{_INVOICE_SQL} WHERE {' AND '.join(where)}{extra} ORDER BY invoice_date DESC NULLS LAST LIMIT :lim", **params, **more, lim=_limit(limit))
        return [_invoice(r) for r in rows]


# ------------------------------------------------------------------ mutations: the same rules and the same code as the REST endpoints
def _who(c: Context) -> str:
    return (c.user or {}).get("email") or "demo@local"


def _audit(c: Context, name: str, status: int, event: str = "request", **detail) -> None:
    auth.audit(c.user, "POST", f"/api/graphql mutation {name}", status, c.ip, event, detail or None)


def _require(info: Info, name: str, role: str, property_ok: bool = False) -> Context:
    """Refuse unless the account has `role` (as REST does for the same change); a property-limited account only where REST allows it.
    With sign-in off (AUTH_MODE=off) everything is open, as for REST."""
    c = _ctx(info)
    if auth.mode() != "on":
        return c
    u = c.user
    if u is None or auth.RANK[u["role"]] < auth.RANK[role]:
        code = 401 if u is None else 403
        _audit(c, name, code, "denied")
        raise GraphQLError("Sign in required" if u is None else f"This needs the {role} role", extensions={"code": code})
    if u.get("property") and not property_ok:
        _audit(c, name, 403, "denied")
        raise GraphQLError(f"Your account is limited to {u['property']}", extensions={"code": 403})
    return c


def _own(c: Context, name: str, contract_id: int | None) -> None:
    """A property-limited account may only change records of contracts at its property."""
    if c.property and contract_id is not None and not c.may_see(contract_id):
        _audit(c, name, 403, "denied", contract_id=contract_id)
        raise GraphQLError(f"Your account is limited to {c.property}", extensions={"code": 403})


def _run(c: Context, name: str, fn, *args, **detail):
    """Call the shared service function; its HTTP errors become GraphQL errors with the same message and code. Every change is audited."""
    try:
        out = fn(*args)
    except HTTPException as e:
        _audit(c, name, e.status_code, **detail)
        raise GraphQLError(str(e.detail), extensions={"code": e.status_code}) from None
    _audit(c, name, 200, **detail)
    return out


@strawberry.type(description="A corrected field: the new value, and the value the pipeline first extracted.")
class FieldCorrection:
    contract_id: int
    field: str
    value: Optional[str]
    original: Optional[str]

    @strawberry.field
    def contract(self, info: Info) -> Optional[Contract]:
        return _contract(_ctx(info), self.contract_id)


@strawberry.type(description="A recorded renewal decision.")
class RenewalDecision:
    id: int
    contract_id: int
    decision: str

    @strawberry.field
    def contract(self, info: Info) -> Optional[Contract]:
        return _contract(_ctx(info), self.contract_id)


@strawberry.input(description="A file to add: its name (with extension: pdf, docx, md, txt, html) and its bytes in base64.")
class DocumentFile:
    filename: str
    content_base64: str


@strawberry.type(description="Files saved into the inbox; the pipeline reads them as soon as it is free (watch Admin → Pipeline).")
class DocumentsAdded:
    saved: list[str]
    started: bool


@strawberry.type(description="Whether a pipeline run was started.")
class PipelineRun:
    started: bool
    message: Optional[str] = None


@strawberry.type
class Mutation:
    @strawberry.mutation(description="Correct an extracted field (reviewer). The correction sticks when the document is read again. "
                                     "Same as PUT /api/contracts/{id}/fields/{field}.")
    def correct_field(self, info: Info, contract_id: int, field: str, value: Optional[str], note: Optional[str] = None) -> FieldCorrection:
        from app.routes_quality import apply_correction

        c = _require(info, "correctField", "reviewer")
        r = _run(c, "correctField", apply_correction, contract_id, field, value, _who(c), note, contract_id=contract_id, field=field)
        return FieldCorrection(contract_id=contract_id, field=r["field"], value=None if r["value"] is None else str(_num(r["value"])),
                               original=r["original"])

    @strawberry.mutation(description="Record a renewal decision: renew, renegotiate, exit or extend (reviewer; a property manager for its own "
                                     "property). Same as POST /api/renewals/decisions.")
    def record_renewal_decision(self, info: Info, contract_id: int, decision: str, owner: Optional[str] = None,
                                note: Optional[str] = None) -> RenewalDecision:
        from app.routes import save_renewal_decision

        c = _require(info, "recordRenewalDecision", "reviewer", property_ok=True)
        _own(c, "recordRenewalDecision", contract_id)
        r = _run(c, "recordRenewalDecision", save_renewal_decision, contract_id, decision, owner, note, _who(c), contract_id=contract_id)
        return RenewalDecision(id=r["id"], contract_id=r["contract_id"], decision=r["decision"])

    @strawberry.mutation(description="Mark an obligation open, done or waived (reviewer; a property manager for its own property). "
                                     "Same as PATCH /api/obligations/{id}.")
    def update_obligation(self, info: Info, id: int, status: str, note: Optional[str] = None,
                          completed_on: Optional[dt.date] = None) -> Obligation:
        from app.routes_vmo import obligation_contract, update_obligation

        c = _require(info, "updateObligation", "reviewer", property_ok=True)
        _own(c, "updateObligation", obligation_contract(id))
        return _obligation(_run(c, "updateObligation", update_obligation, id, status, note, completed_on, obligation_id=id))

    @strawberry.mutation(description="Add documents (admin): saved into the inbox and read by the pipeline; identical files already read are "
                                     "skipped. `status: \"draft\"` for supplier drafts. Same as POST /api/admin/pipeline/files.")
    def add_documents(self, info: Info, files: list[DocumentFile], category: Optional[str] = None, owner: Optional[str] = None,
                      status: str = "active") -> DocumentsAdded:
        from app.routes_admin import save_and_read_files

        c = _require(info, "addDocuments", "admin")
        r = _run(c, "addDocuments", save_and_read_files, [(f.filename, f.content_base64) for f in files], category, owner, status,
                 files=[f.filename for f in files])
        return DocumentsAdded(saved=r["saved"], started=r["started"])

    @strawberry.mutation(description="Start a run of every pipeline now (admin). Same as POST /api/admin/pipeline/run.")
    def run_pipeline(self, info: Info) -> PipelineRun:
        from app.routes_admin import start_pipeline_run

        c = _require(info, "runPipeline", "admin")
        r = _run(c, "runPipeline", start_pipeline_run)
        return PipelineRun(started=r["started"], message=r.get("message"))


schema = strawberry.Schema(
    query=Query,
    mutation=Mutation,
    extensions=[      # a fresh instance per request
        lambda: QueryDepthLimiter(max_depth=MAX_DEPTH),
        lambda: MaxTokensLimiter(max_token_count=MAX_TOKENS),
        lambda: MaxAliasesLimiter(max_alias_count=MAX_ALIASES),
    ],
)

router = GraphQLRouter(schema, path="/api/graphql", context_getter=get_context, graphql_ide="graphiql")
