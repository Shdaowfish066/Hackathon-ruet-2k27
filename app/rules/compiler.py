"""English rule text -> compiled rule (Rule Language §1).

* The outcome (decision / reason / freeze / stop) uses a fixed vocabulary, so it is parsed
  deterministically and overrides the model when the parse is unambiguous.
* The condition is produced by Claude, then validated (schema, operators, value types, keywords,
  every number and quoted string of the text present). One retry with the errors on failure.
* Results are cached by exact text (memory + JSON file), so a text is compiled once.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time

from ..features import EVENT_FIELDS, is_defined
from .prompt import SYSTEM_PROMPT

log = logging.getLogger("nightwatch.compiler")

MODEL = os.environ.get("NIGHTWATCH_MODEL", "claude-sonnet-5-5")
# Provider: "deepseek" when DEEPSEEK_API_KEY is set (or NIGHTWATCH_PROVIDER says so), else Claude.
PROVIDER = os.environ.get("NIGHTWATCH_PROVIDER") or ("deepseek" if os.environ.get("DEEPSEEK_API_KEY") else "anthropic")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
DEEPSEEK_BASE = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
CALL_TIMEOUT_S = float(os.environ.get("NIGHTWATCH_CALL_TIMEOUT", "20"))
TOTAL_CAP_S = float(os.environ.get("NIGHTWATCH_COMPILE_CAP", "40"))
CACHE_FILE = os.environ.get("NIGHTWATCH_CACHE", os.path.join(os.path.dirname(__file__), "..", "..", "rule_cache.json"))

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}

# Numbers that are part of a keyword's own definition (so the text may say them).
KEYWORD_NUMBERS = {"f.small_card_10m": "100", "f.dev_big_60m": "10000",
                   "txn.amount_pct_of_monthly_avg": "100 1", "txn.hour": "0 23"}

QUOTE_RE = re.compile(r'"([^"]*)"|“([^”]*)”')
NUM_RE = re.compile(r"(?<![\w.])-?\d+(?![\w.]*\d)")


class CompileError(Exception):
    pass


# ---- deterministic outcome parse -----------------------------------------------------------

def _strip_quotes(text: str) -> str:
    return QUOTE_RE.sub(" ", text)


def parse_outcome(text: str) -> dict:
    """Best-effort deterministic parse of the outcome. Keys present only when unambiguous."""
    t = _strip_quotes(text).lower().replace("’", "'")
    out = {}
    dec = set()
    if re.search(r"\bapprov", t):
        dec.add("APPROVE")
    if re.search(r"\b(hold|holds|holding|held)\b", t):
        dec.add("HOLD")
    if re.search(r"\bdeclin", t):
        dec.add("DECLINE")
    if len(dec) == 1:
        out["decision"] = dec.pop()
    reasons = set()
    for phrase, code in (("account takeover", "ACCOUNT_TAKEOVER"), ("mule activity", "MULE_ACTIVITY"),
                         ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
                         ("card testing", "CARD_TESTING"), ("dormant reactivation", "DORMANT_REACTIVATION"),
                         ("no fraud reason", "NONE")):
        if phrase in t:
            reasons.add(code)
    if len(reasons) == 1:
        out["reason"] = reasons.pop()
    out["freeze"] = bool(re.search(r"\bfr(eez|oz)", t))
    stop = bool(re.search(r"(don't|do not|doesn't|never|no) (check|checking|look at|evaluate)[\w ]{0,20}further rules|no further rules", t))
    cont = bool(re.search(r"keep(s|ing)? checking the rest|checking the rest", t))
    if stop != cont:
        out["stop"] = stop
    return out


# ---- validation ----------------------------------------------------------------------------

def _validate_cond(c, depth: int, errors: list, facts: list, values: list):
    if depth > 8:
        errors.append("nesting too deep")
        return
    if not isinstance(c, dict):
        errors.append(f"condition is not an object: {c!r}")
        return
    keys = set(c.keys())
    if keys in ({"all"}, {"any"}):
        k = keys.pop()
        if not isinstance(c[k], list):
            errors.append(f"'{k}' must be an array")
            return
        for ch in c[k]:
            _validate_cond(ch, depth + 1, errors, facts, values)
        return
    if keys == {"not"}:
        _validate_cond(c["not"], depth + 1, errors, facts, values)
        return
    if not keys <= {"fact", "op", "value"} or "fact" not in keys or "op" not in keys:
        errors.append(f"bad condition keys {sorted(keys)}")
        return
    f, op, v = c["fact"], c["op"], c.get("value")
    if not isinstance(f, str):
        errors.append("fact must be a string")
        return
    if op not in OPS:
        errors.append(f"unknown operator {op!r}")
    if f.startswith("UNDEFINED."):
        pass
    elif f.startswith("event."):
        if f not in EVENT_FIELDS:
            errors.append(f"unknown event field {f!r} (use UNDEFINED.<name> if the table has no such field)")
    elif not is_defined(f):
        errors.append(f"unknown keyword {f!r}; use an exact keyword from the table, or UNDEFINED.<name> if the table does not define it")
    if op in ("gt", "gte", "lt", "lte") and type(v) is not int:
        errors.append(f"{op} needs an integer value")
    if op in ("in", "not_in") and not isinstance(v, list):
        errors.append(f"{op} needs an array value")
    if op == "contains_any" and (not isinstance(v, list) or not all(isinstance(x, str) for x in v)):
        errors.append("contains_any needs an array of strings")
    facts.append(f)
    if isinstance(v, list):
        values.extend(v)
    else:
        values.append(v)


def validate_rule(text: str, rule: dict) -> list:
    errors = []
    if not isinstance(rule, dict):
        return ["output is not a JSON object"]
    then = rule.get("then")
    if not isinstance(then, dict):
        errors.append("missing 'then'")
    else:
        if then.get("decision") not in DECISIONS:
            errors.append("bad decision")
        if then.get("reason") not in REASONS:
            errors.append("bad reason")
        if not isinstance(then.get("freeze", False), bool):
            errors.append("freeze must be boolean")
    if not isinstance(rule.get("stop"), bool):
        errors.append("stop must be boolean")
    facts, values = [], []
    if "when" not in rule:
        errors.append("missing 'when'")
    else:
        _validate_cond(rule["when"], 0, errors, facts, values)
    return errors


def soft_check(text: str, rule: dict) -> list:
    """Heuristic checks: numbers and quoted strings of the text appear in the rule."""
    errors, facts, values = [], [], []
    _validate_cond(rule["when"], 0, [], facts, values)

    # Every quoted string of the text must appear as a string value.
    str_vals = {v for v in values if isinstance(v, str)}
    for m in QUOTE_RE.finditer(text):
        q = m.group(1) if m.group(1) is not None else m.group(2)
        if q not in str_vals:
            errors.append(f'quoted value "{q}" from the text is not used exactly as a string value')
    # Every number of the text (outside quotes) must appear somewhere in the rule.
    intrinsic = " ".join(KEYWORD_NUMBERS.get(f, "") for f in facts)
    blob = json.dumps(values, ensure_ascii=False) + " " + " ".join(facts) + " " + intrinsic
    nums_in_rule = set(re.findall(r"-?\d+", blob))
    for n in NUM_RE.findall(_strip_quotes(text)):
        if n not in nums_in_rule and n.lstrip("-") not in nums_in_rule:
            errors.append(f"number {n} from the text does not appear in the rule")
    return errors


# ---- LLM -----------------------------------------------------------------------------------

def _extract_json(s: str):
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```\w*\s*|\s*```$", "", s)
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j < i:
        raise CompileError("no JSON object in model output")
    return json.loads(s[i:j + 1])


class Compiler:
    def __init__(self):
        self._client = None
        self._http = None
        self.cache: dict[str, dict] = {}
        self.inflight: dict[str, asyncio.Future] = {}
        self.sem = asyncio.Semaphore(int(os.environ.get("NIGHTWATCH_LLM_CONCURRENCY", "12")))
        self._load_cache()

    @property
    def client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.AsyncAnthropic(max_retries=1)
        return self._client

    def _load_cache(self):
        try:
            with open(CACHE_FILE, encoding="utf-8") as fh:
                self.cache = json.load(fh)
            log.info("loaded %d cached rules", len(self.cache))
        except FileNotFoundError:
            self.cache = {}
        except Exception:
            log.exception("could not read rule cache")
            self.cache = {}

    def _save_cache(self):
        try:
            tmp = CACHE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.cache, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, CACHE_FILE)
        except Exception:
            log.exception("could not write rule cache")

    async def _call(self, user_content: str) -> str:
        if PROVIDER == "deepseek":
            return await self._call_deepseek(user_content)
        return await self._call_claude(user_content)

    async def _call_deepseek(self, user_content: str) -> str:
        """DeepSeek chat completions (OpenAI-compatible), JSON mode, temperature 0."""
        import httpx
        if self._http is None:
            self._http = httpx.AsyncClient(base_url=DEEPSEEK_BASE, timeout=CALL_TIMEOUT_S)
        async with self.sem:
            r = await self._http.post("/chat/completions", headers={
                "Authorization": f"Bearer {os.environ['DEEPSEEK_API_KEY']}"}, json={
                "model": DEEPSEEK_MODEL, "temperature": 0, "max_tokens": 2000,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                             {"role": "user", "content": user_content}]})
        if r.status_code != 200:
            raise CompileError(f"DeepSeek HTTP {r.status_code}: {r.text[:200]}")
        return r.json()["choices"][0]["message"]["content"] or ""

    async def _call_claude(self, user_content: str) -> str:
        async with self.sem:
            resp = await self.client.with_options(timeout=CALL_TIMEOUT_S).beta.messages.create(
                model=MODEL,
                max_tokens=4000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                thinking={"type": "between_tools"},
                output_config={"effort": "low"},
                system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user_content}],
            )
        if resp.stop_reason == "refusal":
            raise CompileError("model refused")
        return "".join(b.text for b in resp.content if b.type == "text")

    async def _compile_text(self, text: str) -> dict:
        outcome = parse_outcome(text)
        prompt = f"Text: {text}\nJSON:"
        last_errors = []
        for attempt in range(2):
            content = prompt if attempt == 0 else (
                f"{prompt}\n\nYour previous answer was:\n{raw}\nIt was rejected: "
                f"{'; '.join(last_errors)}. Fix it and output only the corrected JSON.")
            t0 = time.monotonic()
            raw = await self._call(content)
            log.info("LLM compile attempt %d took %.2fs", attempt + 1, time.monotonic() - t0)
            try:
                rule = _extract_json(raw)
            except Exception as e:  # noqa: BLE001
                last_errors = [f"invalid JSON: {e}"]
                continue
            # The fixed outcome vocabulary wins over the model when unambiguous.
            if isinstance(rule.get("then"), dict):
                for k in ("decision", "reason", "freeze"):
                    if k in outcome and rule["then"].get(k) != outcome[k]:
                        log.warning("outcome %s: model %r, parser %r", k, rule["then"].get(k), outcome[k])
                        rule["then"][k] = outcome[k]
                rule["then"].setdefault("freeze", False)
                if rule["then"].get("decision") != "DECLINE":
                    rule["then"]["freeze"] = False
            if "stop" in outcome and rule.get("stop") != outcome["stop"]:
                log.warning("stop: model %r, parser %r", rule.get("stop"), outcome["stop"])
                rule["stop"] = outcome["stop"]
            hard = validate_rule(text, rule)
            soft = [] if hard else soft_check(text, rule)
            last_errors = hard + soft
            if not last_errors:
                return {"when": rule["when"], "then": rule["then"], "stop": rule["stop"]}
            log.warning("compile attempt %d rejected: %s", attempt + 1, last_errors)
            if not hard and attempt == 1:  # only heuristic doubts left: trust the model
                return {"when": rule["when"], "then": rule["then"], "stop": rule["stop"]}
        raise CompileError("; ".join(last_errors))

    async def compile_text(self, text: str) -> dict:
        if text in self.cache:
            return self.cache[text]
        fut = self.inflight.get(text)
        if fut is None:
            fut = asyncio.ensure_future(self._compile_text(text))
            self.inflight[text] = fut
            try:
                result = await fut
            finally:
                self.inflight.pop(text, None)
            self.cache[text] = result
            self._save_cache()
            return result
        return await asyncio.shield(fut)

    async def compile_ruleset(self, raw: dict):
        """Return (compiled_ruleset, ok). ok=False means a 422 (nothing usable compiled)."""
        rules = raw.get("rules") or []
        enabled = [r for r in rules if r.get("enabled")]

        async def one(r):
            try:
                return await self.compile_text(r["text"])
            except Exception as e:  # noqa: BLE001
                log.error("rule %s failed to compile: %s", r.get("id"), e)
                return None

        try:
            compiled = await asyncio.wait_for(asyncio.gather(*(one(r) for r in enabled)), TOTAL_CAP_S)
        except asyncio.TimeoutError:
            log.error("ruleset %s compile exceeded %.0fs", raw.get("version"), TOTAL_CAP_S)
            compiled = [self.cache.get(r["text"]) for r in enabled]
        out_rules = []
        for r, c in zip(enabled, compiled):
            out_rules.append({"id": r["id"], "priority": r["priority"], "enabled": True,
                              "when": c["when"] if c else None,
                              "then": c["then"] if c else None,
                              "stop": c["stop"] if c else False})
        ok = not enabled or any(c is not None for c in compiled)
        return {"version": raw.get("version"), "default": raw["default"], "rules": out_rules}, ok
