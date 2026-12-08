"""Model backends behind one interface.

* ClaudeBackend   - Claude through the Anthropic SDK (Messages API tool use, server-side refusal fallbacks,
                    prompt caching).
* OfflineBackend  - a deterministic L1 analyst speaking the same tool-use protocol, so the demo, tests and CI evals
                    run without an API key. It is also the baseline the live model is scored against.
* ScriptedBackend - replays fixed turns, to test guardrails against a misbehaving model.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol

PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
DEFAULT_MODEL = "claude-opus-5-5"


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ModelTurn:
    content: list[Any]
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str
    model: str
    usage: dict[str, int] = field(default_factory=dict)
    request_id: str | None = None


class ModelBackend(Protocol):
    name: str

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn: ...


class ClaudeBackend:
    name = "claude"

    def __init__(self, model: str | None = None, effort: str = "high"):
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - optional extra
            raise RuntimeError(
                'pip install "sanctions-triage-agent[claude]" to use the Claude backend'
            ) from e
        self.client = anthropic.Anthropic()  # ANTHROPIC_API_KEY, or an `ant auth login` profile
        self.model = model or os.environ.get("SANCTRI_MODEL", DEFAULT_MODEL)
        self.effort = effort

    def create(
        self, *, system: str, messages: list[dict], tools: list[dict]
    ) -> ModelTurn:  # pragma: no cover
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=messages,
            tools=tools,
            cache_control={"type": "ephemeral"},
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        text = "\n".join(b.text for b in resp.content if b.type == "text")
        u = resp.usage
        usage = {
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
        }
        return ModelTurn(
            list(resp.content),
            calls,
            text,
            resp.stop_reason or "end_turn",
            resp.model,
            usage,
            getattr(resp, "_request_id", None),
        )


# --------------------------------------------------------------------------- offline analyst
class OfflineBackend:
    """Deterministic L1 analyst: read every alert, get the engine's evidence, close only what policy allows with the
    engine's reasons, and escalate the rest with a narrative."""

    name = "offline"
    model = "offline-analyst"

    def __init__(self) -> None:
        self.phase = 0
        self.alerts: dict[str, dict] = {}
        self.pending: dict[str, tuple[str, str]] = {}
        self.done: dict[str, str] = {}

    def _turn(self, text: str, calls: list[tuple[str, str, dict]]) -> ModelTurn:
        tcs = [ToolCall(i, n, inp) for i, n, inp in calls]
        content: list[Any] = [{"type": "text", "text": text}] if text else []
        content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in tcs]
        return ModelTurn(content, tcs, text, "tool_use" if tcs else "end_turn", self.model)

    @staticmethod
    def _results(messages: list[dict]) -> dict[str, tuple[dict, bool]]:
        last = messages[-1]["content"] if messages else []
        out = {}
        if isinstance(last, list):
            for b in last:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    out[b["tool_use_id"]] = (json.loads(b["content"]), bool(b.get("is_error")))
        return out

    def _calls(self, prefix: str, items: list[tuple[str, str, dict]]) -> list[tuple[str, str, dict]]:
        out = []
        for i, (aid, name, inp) in enumerate(items):
            tid = f"{prefix}-{i:03d}"
            self.pending[tid] = (name, aid)
            out.append((tid, name, inp))
        return out

    @staticmethod
    def narrative(alert: dict, ev: dict) -> str:
        lines = [
            f"{alert['party']['name']} ({alert['party']['role']}) vs "
            f"{alert.get('list_entry_record', {}).get('name', alert['matched'])}, score {alert['score']}."
        ]
        lines += [f"{e['factor']}: {e['result']} ({e['detail']})" for e in ev.get("evidence", [])]
        if ev.get("prior_clearances"):
            c = ev["prior_clearances"][0]
            lines.append(f"Prior clearance by {c['decided_by']} on {c['decided_on']}: {c['note']}")
        if ev.get("blockers"):
            lines.append("Not closable: " + "; ".join(ev["blockers"]))
        return " ".join(lines)[:1200]

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        res = self._results(messages)
        got = {tid: (self.pending.pop(tid, ("?", "?")), payload, err) for tid, (payload, err) in res.items()}
        self.phase += 1
        if self.phase == 1:
            return self._turn("Listing open alerts.", [("l-0", "list_alerts", {})])
        if self.phase == 2:
            items = []
            for a in res["l-0"][0]["alerts"]:
                self.alerts[a["alert_id"]] = {}
                items.append((a["alert_id"], "get_alert", {"alert_id": a["alert_id"]}))
                items.append((a["alert_id"], "compare_evidence", {"alert_id": a["alert_id"]}))
            return self._turn("Reading each alert and comparing identifiers.", self._calls("r", items))
        if self.phase == 3:
            for (name, aid), payload, err in got.values():
                if not err:
                    self.alerts[aid]["alert" if name == "get_alert" else "evidence"] = payload
            items = []
            for aid, d in self.alerts.items():
                a, ev = d.get("alert"), d.get("evidence")
                if not a or not ev:
                    items.append(
                        (
                            aid,
                            "escalate",
                            {
                                "alert_id": aid,
                                "suspected": "other",
                                "priority": "standard",
                                "narrative": "Could not read the alert or its evidence.",
                            },
                        )
                    )
                    continue
                text = self.narrative(a, ev)
                if ev["close_eligible"]:
                    items.append(
                        (
                            aid,
                            "close_false_positive",
                            {"alert_id": aid, "reasons": ev["closable_reasons"], "narrative": text},
                        )
                    )
                    continue
                blockers = " ".join(ev["blockers"])
                if a["kind"] == "country" or "embargoed" in blockers:
                    sus, pri = "country_exposure", "urgent"
                elif "strong identifier" in blockers or a["score"] >= 0.97 and not ev["conflict_weight"]:
                    sus, pri = "potential_true_match", "urgent"
                else:
                    sus, pri = "insufficient_information", "standard"
                items.append(
                    (aid, "escalate", {"alert_id": aid, "suspected": sus, "priority": pri, "narrative": text})
                )
            return self._turn("Closing what policy allows and escalating the rest.", self._calls("d", items))
        if self.phase == 4:
            items = []
            for (name, aid), payload, err in got.values():
                self.done[aid] = "error" if err else name
                if err and name != "escalate":
                    items.append(
                        (
                            aid,
                            "escalate",
                            {
                                "alert_id": aid,
                                "suspected": "other",
                                "priority": "standard",
                                "narrative": f"Closure refused: {payload.get('error', '')[:600]}",
                            },
                        )
                    )
            if items:
                return self._turn("Escalating what policy refused.", self._calls("e", items))
        return self._turn("Done.\n" + "\n".join(f"- {a}: {self.done.get(a, 'n/a')}" for a in self.alerts), [])


class ScriptedBackend:
    name = "scripted"
    model = "scripted"

    def __init__(self, turns: list[list[tuple[str, dict]]], final_text: str = "done"):
        self.turns, self.final_text, self.i = turns, final_text, 0

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        if self.i >= len(self.turns):
            return ModelTurn(
                [{"type": "text", "text": self.final_text}], [], self.final_text, "end_turn", self.model
            )
        calls = [ToolCall(f"s{self.i}-{k}", n, inp) for k, (n, inp) in enumerate(self.turns[self.i])]
        self.i += 1
        return ModelTurn(
            [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls],
            calls,
            "",
            "tool_use",
            self.model,
        )


def cost_usd(model: str, usage: dict[str, int]) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return round((usage.get("input_tokens", 0) * pin + usage.get("output_tokens", 0) * pout) / 1e6, 4)
