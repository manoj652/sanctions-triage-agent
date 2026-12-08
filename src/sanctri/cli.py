"""`sanctri` command line: screen payments, triage alerts with the agent, record L2 and QA decisions, evaluate."""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import date
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__
from .agent import RunReport, run
from .audit import AuditLog, verify
from .decisions import DecisionError, decide, qa_review
from .model import ClaudeBackend, ModelBackend, OfflineBackend
from .store import Store

app = typer.Typer(
    add_completion=False, no_args_is_help=True, help="AI triage agent for sanctions screening alerts."
)
console = Console()
HOME = typer.Option(
    Path(os.environ.get("SANCTRI_HOME", ".sanctri")), "--home", help="screening.db, audit.jsonl"
)
OFFLINE = typer.Option(False, "--offline", help="Use the deterministic offline analyst instead of Claude.")
REF = typer.Option(
    None, "--reference", help="Folder with watchlist.json, customers.json, prior_decisions.json"
)


def _backend(offline: bool) -> ModelBackend:
    return OfflineBackend() if offline else ClaudeBackend()


def _open(home: Path, ref: Path | None = None) -> tuple[Store, AuditLog]:
    home.mkdir(parents=True, exist_ok=True)
    store = Store(home / "screening.db")
    if ref:
        load = lambda n: json.loads((ref / n).read_text(encoding="utf-8")) if (ref / n).exists() else []  # noqa: E731
        store.load_reference(load("watchlist.json"), load("customers.json"), load("prior_decisions.json"))
    elif not store.watchlist():
        from .sample import CUSTOMERS, PRIOR_DECISIONS, WATCHLIST

        store.load_reference(WATCHLIST, CUSTOMERS, PRIOR_DECISIONS)
    return store, AuditLog(home / "audit.jsonl")


def _report(rep: RunReport, store: Store) -> None:
    s = rep.screening
    console.print(
        f"\n[bold]{rep.run_id}[/]  payments {s['payments']} · alerts {s['alerts']} · model {rep.model} · "
        f"turns {rep.turns} · cost ${rep.cost_usd:.4f}"
    )
    t = Table(header_style="bold")
    for col in ("alert", "payment / party / entry", "outcome", "detail", "payment status"):
        t.add_column(col)
    for a in rep.actions:
        detail = (
            ", ".join(a.get("reasons", [])) + (" · QA" if a.get("qa") else "")
            if a["action"] == "close"
            else a.get("suspected", "")
        )
        pay = store.payment(a["key"].split("/")[0])
        t.add_row(
            a["alert_id"],
            a["key"],
            a["action"] + (" (harness)" if a.get("by") == "harness" else ""),
            detail,
            pay["status"] if pay else "",
        )
    console.print(t)
    if rep.violations:
        console.print(f"[yellow]{len(rep.violations)} action(s) refused by policy[/]")
    console.print(
        "  L2: [bold]sanctri decide AL-… --analyst <name> --decision true_match|false_positive --note …[/]"
        "\n  QA: [bold]sanctri qa AL-… --reviewer <name> --agree|--disagree[/]"
    )
    if rep.final_text:
        console.print(f"\n[dim]{rep.final_text}[/]")


@app.callback()
def main(version: bool = typer.Option(False, "--version", is_eager=True)) -> None:
    if version:
        console.print(__version__)
        raise typer.Exit()


@app.command()
def examples(out: Path = typer.Option(Path("examples"), "--out")) -> None:
    """Write the synthetic watchlist, customers, payments and prior decisions."""
    from .sample import write_examples

    for p in write_examples(out):
        console.print(f"wrote {p}")


@app.command()
def demo(
    home: Path = typer.Option(Path(".sanctri-demo"), "--home"),
    offline: bool = typer.Option(True, "--offline/--claude"),
) -> None:
    """Screen the synthetic payments and triage the alerts (offline by default) in a fresh folder."""
    from .sample import AS_OF, PAYMENTS

    shutil.rmtree(home, ignore_errors=True)
    store, audit = _open(home)
    _report(run(store, PAYMENTS, _backend(offline), audit, date.fromisoformat(AS_OF)), store)
    console.print(f"\nAudit chain: {'intact' if not verify(home / 'audit.jsonl') else 'BROKEN'}")


@app.command("run")
def run_cmd(
    payments: Path = typer.Argument(..., help="payments.json"),
    reference: Path = REF,
    home: Path = HOME,
    offline: bool = OFFLINE,
) -> None:
    """Screen a batch of payments and triage the alerts."""
    store, audit = _open(home, reference)
    _report(
        run(store, json.loads(payments.read_text(encoding="utf-8")), _backend(offline), audit, date.today()),
        store,
    )


@app.command()
def watch(
    folder: Path = typer.Argument(..., help="Drop folder for payments*.json batches"),
    reference: Path = REF,
    home: Path = HOME,
    offline: bool = OFFLINE,
    interval: float = typer.Option(10.0, "--interval"),
    once: bool = typer.Option(False, "--once"),
) -> None:
    """Automation: screen and triage every payment batch dropped into a folder, then move it to processed/."""
    store, audit = _open(home, reference)
    done = folder / "processed"
    done.mkdir(parents=True, exist_ok=True)
    while True:
        for f in sorted(folder.glob("*.json")):
            _report(
                run(store, json.loads(f.read_text(encoding="utf-8")), _backend(offline), audit, date.today()),
                store,
            )
            f.replace(done / f.name)
        if once:
            return
        time.sleep(interval)


@app.command()
def alerts(home: Path = HOME, status: str = typer.Option("all", "--status")) -> None:
    """List alerts and the status of their payments."""
    store, _ = _open(home)
    t = Table(header_style="bold")
    for col in ("alert", "key", "score", "status", "payment"):
        t.add_column(col)
    for a in store.alerts(status=None if status == "all" else status):
        t.add_row(
            a["id"], a["key"], f"{a['score']:.3f}", a["status"], store.payment(a["payment_id"])["status"]
        )
    console.print(t)


@app.command()
def show(alert_id: str, home: Path = HOME) -> None:
    """Show an alert with the agent's disposition and narrative."""
    store, _ = _open(home)
    a = store.alert(alert_id)
    if a is None:
        raise typer.BadParameter(f"unknown alert {alert_id}")
    console.print_json(
        json.dumps({k: a[k] for k in ("id", "key", "kind", "score", "status", "party", "disposition")})
    )


@app.command("decide")
def decide_cmd(
    alert_id: str,
    analyst: str = typer.Option(..., "--analyst"),
    decision: str = typer.Option(..., "--decision", help="true_match | false_positive"),
    note: str = typer.Option(..., "--note"),
    home: Path = HOME,
) -> None:
    """L2 analyst decision on an escalated alert."""
    store, audit = _open(home)
    try:
        r = decide(store, alert_id, analyst, decision, note, audit)
    except DecisionError as e:
        console.print(f"[red]refused:[/] {e}")
        raise typer.Exit(1) from e
    console.print(f"{alert_id}: {decision}; payment {r['payment']} is {r['payment_status']}")


@app.command("qa")
def qa_cmd(
    alert_id: str,
    reviewer: str = typer.Option(..., "--reviewer"),
    agree: bool = typer.Option(..., "--agree/--disagree"),
    note: str = "",
    home: Path = HOME,
) -> None:
    """QA review of an agent closure."""
    store, audit = _open(home)
    try:
        r = qa_review(store, alert_id, reviewer, agree, note, audit)
    except DecisionError as e:
        console.print(f"[red]refused:[/] {e}")
        raise typer.Exit(1) from e
    console.print(f"{alert_id}: QA {'agrees' if agree else 'disagrees'}; payment is {r['payment_status']}")


@app.command("verify-audit")
def verify_audit(home: Path = HOME) -> None:
    """Check the audit log's hash chain."""
    problems = verify(home / "audit.jsonl")
    if problems:
        for p in problems:
            console.print(f"[red]{p}[/]")
        raise typer.Exit(1)
    console.print("audit chain intact")


@app.command("eval")
def eval_cmd(
    out: Path = typer.Option(Path("reports/eval"), "--out"), live: bool = typer.Option(False, "--live")
) -> None:
    """Score the agent on the 12 planted alerts (offline; --live adds Claude)."""
    from .evals import markdown, run_eval, save

    results = [run_eval(OfflineBackend())]
    if live:
        results.append(run_eval(ClaudeBackend()))
    save(results, out)
    console.print(markdown(results), markup=False, highlight=False)
    if not all(r.passed for r in results):
        raise typer.Exit(1)


@app.command()
def serve(home: Path = HOME, host: str = "127.0.0.1", port: int = 8000) -> None:
    """Alert queue and REST API."""
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(home), host=host, port=port)
