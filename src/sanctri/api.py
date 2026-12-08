"""REST API and a minimal L2/QA queue. People record decisions here; the API cannot close or confirm on its own."""

from __future__ import annotations

from html import escape
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .audit import AuditLog, verify
from .decisions import DecisionError, decide, qa_review
from .store import Store


class L2(BaseModel):
    analyst: str = Field(min_length=2, max_length=80)
    decision: str = Field(pattern="^(true_match|false_positive)$")
    note: str = Field(min_length=10, max_length=1000)


class QA(BaseModel):
    reviewer: str = Field(min_length=2, max_length=80)
    agree: bool
    note: str = Field("", max_length=1000)


def create_app(home: str | Path) -> FastAPI:
    h = Path(home)
    store, audit = Store(h / "screening.db"), AuditLog(h / "audit.jsonl")
    app = FastAPI(title="sanctions-triage-agent", version="0.1.0")

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "audit_chain_intact": not verify(h / "audit.jsonl")}

    @app.get("/alerts")
    def alerts(status: str | None = None) -> list[dict]:
        return store.alerts(status=status)

    @app.post("/alerts/{aid}/decision")
    def l2(aid: str, d: L2) -> dict:
        try:
            return decide(store, aid, d.analyst, d.decision, d.note, audit)
        except DecisionError as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/alerts/{aid}/qa")
    def qa(aid: str, d: QA) -> dict:
        try:
            return qa_review(store, aid, d.reviewer, d.agree, d.note, audit)
        except DecisionError as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/audit")
    def audit_log(run_id: str | None = None) -> list[dict]:
        return audit.records(run_id)

    @app.get("/", response_class=HTMLResponse)
    def queue() -> str:
        rows = ""
        for a in store.alerts(status="escalated") + store.alerts(status="closed_qa"):
            d = a["disposition"]
            rows += (
                f"<tr><td>{escape(a['id'])}</td><td>{escape(a['status'])}</td><td>{escape(a['key'])}</td>"
                f"<td class=n>{a['score']:.3f}</td><td>{escape(d.get('suspected') or ', '.join(d.get('reasons', [])))}</td>"
                f"<td>{escape(d.get('narrative', ''))}</td></tr>"
            )
        return _PAGE.replace("{rows}", rows or "<tr><td colspan=6>Nothing waiting.</td></tr>")

    return app


_PAGE = """<!doctype html><html><head><meta charset=utf-8><title>Sanctions alert queue</title>
<style>body{font:14px system-ui;margin:32px;color:#14171c}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #e3e6eb;padding:8px;text-align:left;vertical-align:top}.n{text-align:right}</style>
</head><body><h1>Alerts waiting for a person</h1>
<p>Escalated alerts need an L2 decision (<code>POST /alerts/{id}/decision</code>); agent closures sampled for QA need a
review (<code>POST /alerts/{id}/qa</code>). Their payments stay held until then.</p>
<table><tr><th>Alert</th><th>Status</th><th>Payment / party / entry</th><th class=n>Score</th><th>Agent finding</th>
<th>Narrative</th></tr>{rows}</table></body></html>"""
