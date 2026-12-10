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

import difflib

from ..features import BUILTINS, EVENT_FIELDS, FEATURES, is_defined
from .prompt import KEYWORD_TABLE, SYSTEM_PROMPT

log = logging.getLogger("nightwatch.compiler")

MODEL = os.environ.get("NIGHTWATCH_MODEL", "claude-sonnet-5-5")
# OpenAI-compatible providers: (key env var, base URL, default model, extra request fields).
OPENAI_COMPAT = {
    "cerebras": ("CEREBRAS_API_KEY", "https://api.cerebras.ai/v1", "gpt-oss-120b",
                 {"reasoning_effort": os.environ.get("NIGHTWATCH_REASONING", "medium")}),
    "groq": ("GROQ_API_KEY", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b",
             {"reasoning_effort": os.environ.get("NIGHTWATCH_REASONING", "medium")}),
    "openrouter": ("OPENROUTER_API_KEY", "https://openrouter.ai/api/v1", "openai/gpt-oss-120b",
                   {"reasoning": {"effort": os.environ.get("NIGHTWATCH_REASONING", "medium")},
                    "provider": {"require_parameters": True}}),
    "deepseek": ("DEEPSEEK_API_KEY", "https://api.deepseek.com", "deepseek-chat", {}),
}


def _provider_chain() -> list:
    """Providers to try, in order: NIGHTWATCH_PROVIDER first, then every provider with a key set.
    A call that fails (rate limit, timeout, outage) moves on to the next one."""
    keyed = [n for n, (k, *_r) in OPENAI_COMPAT.items() if os.environ.get(k)]
    if os.environ.get("ANTHROPIC_API_KEY"):
        keyed.append("anthropic")
    first = os.environ.get("NIGHTWATCH_PROVIDER")
    chain = ([first] if first else []) + [n for n in keyed if n != first]
    return chain or ["anthropic"]


PROVIDERS = _provider_chain()
PROVIDER = PROVIDERS[0]
# Batch several texts into one call: default on when the first provider is a rate-limited
# OpenAI-compatible one (Cerebras, Groq, OpenRouter, DeepSeek); off for Claude.
BATCH = os.environ.get("NIGHTWATCH_BATCH", "1" if PROVIDER in OPENAI_COMPAT else "0") == "1"
BATCH_SIZE = int(os.environ.get("NIGHTWATCH_BATCH_SIZE", "10"))
MAX_RATE_WAIT_S = float(os.environ.get("NIGHTWATCH_MAX_RATE_WAIT", "20"))


class RateLimited(Exception):
    def __init__(self, provider: str, wait: float, msg: str):
        super().__init__(f"{provider} rate limited (retry in {wait:.1f}s): {msg}")
        self.wait = wait


def _retry_after(r) -> float:
    h = r.headers.get("retry-after")
    try:
        return float(h)
    except (TypeError, ValueError):
        m = re.search(r"try again in (?:(\d+)m)?([\d.]+)s", r.text)
        return (int(m.group(1) or 0) * 60 + float(m.group(2))) if m else 5.0
CALL_TIMEOUT_S = float(os.environ.get("NIGHTWATCH_CALL_TIMEOUT", "9"))
# Longest a ruleset blocks its session. It is released earlier as soon as a later event of
# the session has waited too long (see Bank._load_rules). Rules still compiling then are
# patched in when they finish, so later events are never starved past the 8 s limit.
TOTAL_CAP_S = float(os.environ.get("NIGHTWATCH_COMPILE_CAP", "25"))
BUNDLED_CACHE = os.path.join(os.path.dirname(__file__), "..", "..", "rule_cache.json")  # shipped in the repo
CACHE_FILE = os.environ.get("NIGHTWATCH_CACHE") or os.path.join(
    os.environ.get("NIGHTWATCH_STATE_DIR", os.path.join(os.path.dirname(__file__), "..", "..", "state")),
    "rule_cache.json")

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}

# Numbers that are part of a keyword's own definition (so the text may say them).
KEYWORD_NUMBERS = {"f.small_card_10m": "100", "f.dev_big_60m": "10000",
                   "txn.amount_pct_of_monthly_avg": "100 1", "txn.hour": "0 23"}

# Event fields of non-money-out types: a rule reading one is almost always a mistranslation
# of a feature about an earlier event (rules only run on money-out events).
NOT_ON_MONEY_OUT = {"event.success", "event.old_device_id", "event.new_device_id", "event.method",
                    "event.beneficiary.account_id", "event.beneficiary.bank", "event.beneficiary.name",
                    "event.ref_seq", "event.verdict", "event.source", "event.source_country"}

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
    # §1.7: freeze is said only as "and freeze the account"; otherwise nothing is said.
    # "frozen" alone may be part of a condition, so it decides nothing here.
    if re.search(r"\bfreez(e|es|ing)\b", t):
        out["freeze"] = True
    elif not re.search(r"\bfroz", t):
        out["freeze"] = False
    stop = bool(re.search(r"(don't|do not|doesn't|never|no) (check|checking|look at|evaluate)[\w ]{0,20}further rules|no further rules", t))
    cont = bool(re.search(r"keep(s|ing)? checking the rest|checking the rest", t))
    if stop != cont:
        out["stop"] = stop
    return out


# ---- validation ----------------------------------------------------------------------------

_KEYWORDS = sorted(set(FEATURES) | set(BUILTINS))
_MEANING = {}
for _line in KEYWORD_TABLE.splitlines():
    _parts = _line.split(None, 1)
    if _parts and _parts[0] in _KEYWORDS and _parts[0] not in _MEANING:
        _MEANING[_parts[0]] = _line.strip()


def _suggest(bad: str) -> str:
    """Closest real keywords (by name, and by the same time window) with their meanings."""
    near = difflib.get_close_matches(bad, _KEYWORDS, n=4, cutoff=0.5)
    win = re.search(r"_(\d+)m$", bad)
    if win:
        near += [k for k in _KEYWORDS if k.endswith(f"_{win.group(1)}m") and k not in near][:4]
    lines = "; ".join(_MEANING.get(k, k) for k in near)
    return ("it is not in the table. Re-read the text and pick the exact keyword whose meaning matches"
            + (f" (closest: {lines})" if lines else "")
            + ". Use UNDEFINED.<name> only if no row of the table has that meaning.")


def _validate_cond(c, depth: int, errors: list, facts: list, values: list, soft=None):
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
            _validate_cond(ch, depth + 1, errors, facts, values, soft)
        return
    if keys == {"not"}:
        _validate_cond(c["not"], depth + 1, errors, facts, values, soft)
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
        # Any dotted path of the event is legal (Rule Language §2.1); an unlisted one is
        # only suspicious, so it is a soft doubt, never a reason to drop the rule.
        if f in NOT_ON_MONEY_OUT and soft is not None:
            soft.append(f"{f!r} never exists on the events rules run on (TRANSFER, MFS_CASHOUT, CARD_TXN, "
                        f"BILL_PAY), so it is always missing. If the text means an earlier event of another "
                        f"type, use the feature keyword for it (for example f.last_reset_method, "
                        f"f.mins_since_reset, f.mins_since_device_change); keep {f!r} only if the text "
                        f"really means a field of this event.")
        elif f not in EVENT_FIELDS and soft is not None:
            soft.append(f"unknown event field {f!r} (use UNDEFINED.<name> if the table has no such field)")
    elif not is_defined(f):
        errors.append(f"unknown keyword {f!r}; " + _suggest(f))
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
    _validate_cond(rule["when"], 0, [], facts, values, errors)

    # Every quoted string of the text must appear as a string value.
    str_vals = {v for v in values if isinstance(v, str)}
    for m in QUOTE_RE.finditer(text):
        q = m.group(1) if m.group(1) is not None else m.group(2)
        if q not in str_vals:
            errors.append(f'quoted value "{q}" from the text is not used exactly as a string value')
    # Every number of the text (outside quotes) must appear somewhere in the rule.
    intrinsic = " ".join(KEYWORD_NUMBERS.get(f, "") for f in facts)
    blob = json.dumps(values, ensure_ascii=False) + " " + " ".join(facts) + " " + intrinsic
    found = re.findall(r"-?\d+", blob)
    nums_in_rule = set(found) | {n.lstrip("-") for n in found}   # "18-25" holds 18 and 25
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
        self._http: dict = {}
        self.cache: dict[str, dict] = {}
        self.inflight: dict[str, asyncio.Future] = {}
        self.sem = asyncio.Semaphore(int(os.environ.get("NIGHTWATCH_LLM_CONCURRENCY", "12")))
        self._load_cache()
        log.info("LLM providers in order: %s (batching %s)", ", ".join(PROVIDERS), "on" if BATCH else "off")

    @property
    def client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.AsyncAnthropic(max_retries=1)
        return self._client

    def _load_cache(self):
        self.cache = {}
        for path in dict.fromkeys((BUNDLED_CACHE, CACHE_FILE)):  # bundled first, live one wins
            try:
                with open(path, encoding="utf-8") as fh:
                    self.cache.update(json.load(fh))
            except FileNotFoundError:
                pass
            except Exception:  # noqa: BLE001
                log.exception("could not read rule cache %s", path)
        log.info("loaded %d cached rules", len(self.cache))

    def _save_cache(self):
        try:
            os.makedirs(os.path.dirname(os.path.abspath(CACHE_FILE)), exist_ok=True)
            tmp = CACHE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.cache, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, CACHE_FILE)
        except Exception:
            log.exception("could not write rule cache")

    async def _call(self, user_content: str, max_tokens: int = 8000) -> str:
        last = None
        for n, provider in enumerate(PROVIDERS):
            for _ in range(3):
                try:
                    if provider in OPENAI_COMPAT:
                        return await self._call_openai_compat(provider, user_content, max_tokens)
                    return await self._call_claude(user_content, max_tokens)
                except RateLimited as e:
                    last = e
                    if n + 1 < len(PROVIDERS) or e.wait > MAX_RATE_WAIT_S:
                        break  # try the next provider instead of waiting
                    log.warning("%s; waiting", e)
                    await asyncio.sleep(e.wait + 0.2)
                except Exception as e:  # noqa: BLE001
                    last = e
                    log.warning("provider %s failed: %r", provider, e)
                    break
        raise last if last else CompileError("no LLM provider")

    async def _call_openai_compat(self, provider: str, user_content: str, max_tokens: int = 8000) -> str:
        """Groq / DeepSeek chat completions (OpenAI-compatible), JSON mode, temperature 0."""
        import httpx
        key_env, base, default_model, extra = OPENAI_COMPAT[provider]
        http = self._http.get(provider)
        if http is None:
            base = os.environ.get("NIGHTWATCH_BASE_URL", base) if provider == PROVIDER else base
            http = self._http[provider] = httpx.AsyncClient(base_url=base, timeout=CALL_TIMEOUT_S)
        model = os.environ.get("NIGHTWATCH_OPENAI_MODEL", default_model) if provider == PROVIDER else default_model
        body = {"model": model, "temperature": 0,
                "max_tokens": max_tokens, "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                             {"role": "user", "content": user_content}], **extra}
        async with self.sem:
            r = await http.post("/chat/completions", json=body,
                                headers={"Authorization": f"Bearer {os.environ[key_env]}"})
        if r.status_code == 429:
            raise RateLimited(provider, _retry_after(r), r.text[:200])
        if r.status_code != 200:
            raise RuntimeError(f"{provider} HTTP {r.status_code}: {r.text[:300]}")
        return r.json()["choices"][0]["message"].get("content") or ""

    async def _call_claude(self, user_content: str, max_tokens: int = 8000) -> str:
        async with self.sem:
            resp = await self.client.with_options(timeout=CALL_TIMEOUT_S).beta.messages.create(
                model=MODEL,
                max_tokens=max_tokens,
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

    async def _compile_text(self, text: str, first=None) -> dict:
        """Compile one text: two attempts, the second told what was wrong with the first.
        `first` is a candidate from a batched call; it stands in for the first attempt."""
        outcome = parse_outcome(text)
        prompt = f"Text: {text}\nJSON:"
        last_errors, raw = [], None
        for attempt in range(2):
            content = prompt if attempt == 0 or raw is None else (
                f"{prompt}\n\nYour previous answer was:\n{raw}\nIt was rejected: "
                f"{'; '.join(last_errors)}. Fix it and output only the corrected JSON.")
            t0 = time.monotonic()
            try:
                if attempt == 0 and first is not None:
                    raw = json.dumps(first, ensure_ascii=False)
                else:
                    raw = await self._call(content)
            except CompileError:
                raise
            except Exception as e:  # noqa: BLE001  (timeout, network, 5xx): retry plainly
                log.warning("LLM call attempt %d failed: %r", attempt + 1, e)
                last_errors, raw = [f"LLM call failed: {e!r}"], None
                continue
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

    async def _compile_batch(self, texts: list) -> dict:
        """One LLM call for several texts (saves requests and tokens on rate-limited providers).
        Returns text -> candidate rule; candidates are checked one by one by _compile_text."""
        body = "\n\n".join(f"Text {i + 1}: {t}" for i, t in enumerate(texts))
        content = (f"Compile each of the following {len(texts)} texts independently, exactly as you "
                   f"would compile a single text. Output one JSON object "
                   f'{{"rules": [rule for text 1, rule for text 2, ...]}} with exactly {len(texts)} '
                   f"rule objects in the same order, nothing else.\n\n{body}\n\nJSON:")
        t0 = time.monotonic()
        raw = await self._call(content, max_tokens=min(32000, 4000 + 1500 * len(texts)))
        log.info("LLM batch of %d took %.2fs", len(texts), time.monotonic() - t0)
        rules = _extract_json(raw).get("rules")
        if not isinstance(rules, list) or len(rules) != len(texts):
            raise CompileError(f"batch answer has {len(rules) if isinstance(rules, list) else 'no'} rules")
        return dict(zip(texts, rules))

    async def _from_batch(self, batch, text: str) -> dict:
        try:
            first = (await batch).get(text)
        except Exception as e:  # noqa: BLE001  batch failed: compile this text alone
            log.warning("batch failed (%r); compiling alone", e)
            first = None
        return await self._compile_text(text, first if isinstance(first, dict) else None)

    def prefetch(self, texts: list):
        """Start compiling uncached texts, batched when the provider is rate-limited."""
        todo = list(dict.fromkeys(t for t in texts if t not in self.cache and t not in self.inflight))
        if len(todo) < 2 or not BATCH:
            return
        for i in range(0, len(todo), BATCH_SIZE):
            chunk = todo[i:i + BATCH_SIZE]
            if len(chunk) < 2:
                continue
            batch = asyncio.ensure_future(self._compile_batch(chunk))
            for t in chunk:
                self._start(t, self._from_batch(batch, t))

    def _start(self, text: str, coro):
        fut = asyncio.ensure_future(coro)
        self.inflight[text] = fut

        def done(f):
            self.inflight.pop(text, None)
            if not f.cancelled() and f.exception() is None:
                self.cache[text] = f.result()
                self._save_cache()
        fut.add_done_callback(done)
        return fut

    async def compile_text(self, text: str) -> dict:
        if text in self.cache:
            return self.cache[text]
        fut = self.inflight.get(text) or self._start(text, self._compile_text(text))
        return await asyncio.shield(fut)

    async def compile_ruleset(self, raw: dict, release=None):
        """Return (compiled_ruleset, ok). ok=False means a 422 (nothing usable compiled)."""
        rules = raw.get("rules") or []
        enabled = [r for r in rules if r.get("enabled")]

        async def one(r):
            try:
                return await self.compile_text(r["text"])
            except Exception as e:  # noqa: BLE001
                log.error("rule %s failed to compile: %s", r.get("id"), e)
                return None

        self.prefetch([r["text"] for r in enabled])
        tasks = [asyncio.ensure_future(one(r)) for r in enabled]
        t0, pending = time.monotonic(), set(tasks)
        while pending:  # never cancels: rules still compiling are patched in later
            _, pending = await asyncio.wait(pending, timeout=0.1)
            if time.monotonic() - t0 >= TOTAL_CAP_S or (release is not None and release()):
                break
        out_rules, late = [], []
        for r, task in zip(enabled, tasks):
            c = task.result() if task.done() else None
            rule = {"id": r["id"], "priority": r["priority"], "enabled": True,
                    "when": c["when"] if c else None,
                    "then": c["then"] if c else None,
                    "stop": c["stop"] if c else False}
            out_rules.append(rule)
            if not task.done():
                log.error("rule %s still compiling after %.1fs; it joins when done",
                          r.get("id"), time.monotonic() - t0)
                late.append((rule, task))
        ok = not enabled or bool(late) or any(r["when"] is not None for r in out_rules)
        return {"version": raw.get("version"), "default": raw["default"], "rules": out_rules,
                "_late": late}, ok
