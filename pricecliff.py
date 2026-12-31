#!/usr/bin/env python3
"""pricecliff: what a dated LLM API price change does to your bill."""

import argparse
import csv
import datetime
import html
import json
import sys
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

DEFAULT_PRICES = Path(__file__).resolve().parent / "prices.json"
TIERS = ("standard", "batch")
PERIODS = ("before", "after")
USAGE_KEYS = ("input", "output", "cached")
CSV_COLUMNS = ("model", "input_tokens", "output_tokens", "cached_tokens")
MILLION = Decimal(1_000_000)
MAX_TOKENS = Decimal("1e18")

# Demo data: invented round numbers, not anyone's real usage.
DEMO_USAGE = {"input": 2_000_000_000, "output": 400_000_000, "cached": 600_000_000}

EQUAL_TOKENS_NOTE = (
    "Alternatives are priced at the same token counts. Models can use different "
    "numbers of tokens for the same task, so this compares price, not quality."
)

EXIT_OK, EXIT_GATE, EXIT_USAGE = 0, 1, 2


class InputError(Exception):
    """Bad user input; reported without a traceback."""


# ---------------------------------------------------------------- input

def parse_count(text, label):
    """Whole non-negative number. Accepts 2000000000, 2_000_000_000 and 2e9."""
    try:
        value = Decimal(str(text).strip())
    except InvalidOperation:
        raise InputError(f"{label}: {text!r} is not a number") from None
    if (not value.is_finite() or value < 0 or value > MAX_TOKENS
            or value != value.to_integral_value()):
        raise InputError(f"{label}: expected a whole number from 0 to 1e18, got {text!r}")
    return int(value)


def check_cached(usage, label):
    if usage["cached"] > usage["input"]:
        raise InputError(
            f"{label}: cached tokens ({usage['cached']}) exceed input tokens "
            f"({usage['input']}); cached is a subset of input"
        )


def parse_rate(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise InputError(f"{label}: expected a number, got {value!r}")
    value = Decimal(value)
    if not value.is_finite() or value < 0:
        raise InputError(f"{label}: price must be a non-negative number")
    return value


def load_prices(path):
    """Read and validate a price table. Rates come back as Decimal."""
    try:
        with open(path, encoding="utf-8-sig") as handle:
            data = json.load(handle, parse_float=Decimal)
    except OSError as exc:
        raise InputError(f"cannot read prices file {path}: {exc.strerror}") from None
    except ValueError as exc:
        raise InputError(f"prices file {path} is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise InputError("prices file: top level must be an object")
    for key in ("source", "checked", "cliff_date"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise InputError(f"prices file: '{key}' must be a non-empty string")
    try:
        datetime.date.fromisoformat(data["cliff_date"]) - datetime.timedelta(days=1)
    except (ValueError, OverflowError):
        raise InputError("prices file: 'cliff_date' must be YYYY-MM-DD") from None
    if data.get("currency", "USD") != "USD":
        raise InputError("prices file: only USD prices are supported")
    models = data.get("models")
    if not isinstance(models, dict) or not models:
        raise InputError("prices file: 'models' must be a non-empty object")
    for name, tiers in models.items():
        if not isinstance(tiers, dict) or not tiers:
            raise InputError(f"prices file: model {name!r} has no tiers")
        for tier, periods in tiers.items():
            if tier not in TIERS:
                raise InputError(f"prices file: {name}: unknown tier {tier!r} (use standard or batch)")
            for period in PERIODS:
                label = f"prices file: {name}.{tier}.{period}"
                rates = periods.get(period) if isinstance(periods, dict) else None
                if not isinstance(rates, dict):
                    raise InputError(f"{label} is missing")
                for key in USAGE_KEYS:
                    if key not in rates:
                        raise InputError(f"{label}.{key} is missing")
                    rates[key] = parse_rate(rates[key], f"{label}.{key}")
                if rates.get("storage") is not None:
                    rates["storage"] = parse_rate(rates["storage"], f"{label}.storage")
    alternatives = data.get("alternatives")
    if alternatives is not None:
        if not isinstance(alternatives, list) or not all(isinstance(a, str) for a in alternatives):
            raise InputError("prices file: 'alternatives' must be a list of model names")
        for alternative in alternatives:
            if alternative not in models:
                raise InputError(f"prices file: alternative {alternative!r} is not in 'models'")
    default = data.get("default_model")
    if default is not None and (not isinstance(default, str) or default not in models):
        raise InputError("prices file: 'default_model' is not in 'models'")
    return data


def read_usage_csv(path):
    """Return {model: usage}, summing all rows of the same model."""
    totals = {}
    try:
        with open(path, newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            fields = [f.strip() for f in (reader.fieldnames or [])]
            missing = [c for c in CSV_COLUMNS if c not in fields]
            if missing:
                raise InputError(f"{path}: missing CSV column(s): {', '.join(missing)}")
            reader.fieldnames = fields
            for row in reader:
                where = f"{path} line {reader.line_num}"
                if None in row or any(row[c] is None for c in CSV_COLUMNS):
                    raise InputError(f"{where}: wrong number of fields")
                model = row["model"].strip()
                if not model:
                    raise InputError(f"{where}: empty model")
                usage = {
                    key: parse_count(row[f"{key}_tokens"], f"{where} {key}_tokens")
                    for key in USAGE_KEYS
                }
                check_cached(usage, where)
                total = totals.setdefault(model, dict.fromkeys(USAGE_KEYS, 0))
                for key in USAGE_KEYS:
                    total[key] += usage[key]
    except OSError as exc:
        raise InputError(f"cannot read {path}: {exc.strerror}") from None
    except (UnicodeDecodeError, csv.Error) as exc:
        raise InputError(f"{path}: not a readable UTF-8 CSV ({exc})") from None
    if not totals:
        raise InputError(f"{path}: no data rows")
    return totals


# ---------------------------------------------------------------- arithmetic

def cost(usage, rates, storage_token_hours=0):
    """Cost in USD by component. None if storage is used but has no rate."""
    storage_rate = rates.get("storage")
    if storage_token_hours and storage_rate is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 60
        parts = {
            "input": (usage["input"] - usage["cached"]) * rates["input"] / MILLION,
            "cached": usage["cached"] * rates["cached"] / MILLION,
            "output": usage["output"] * rates["output"] / MILLION,
            "storage": storage_token_hours * (storage_rate or 0) / MILLION,
        }
        parts["total"] = sum(parts.values())
    return parts


def bill(prices, usage_by_model, tier, period, storage=0):
    """Total across models; None if any model lacks the tier or a storage rate."""
    total = dict.fromkeys(("input", "cached", "output", "storage", "total"), Decimal(0))
    for model, usage in usage_by_model.items():
        periods = prices["models"][model].get(tier)
        parts = cost(usage, periods[period], storage) if periods else None
        if parts is None:
            return None
        for key in total:
            total[key] += parts[key]
    return total


def percent(part, whole):
    return part / whole * 100 if whole else None


def analyze(prices, usage_by_model, tier, storage=0):
    models = list(usage_by_model)
    if storage and len(models) > 1:
        raise InputError("--cache-storage-token-hours needs a single model; add --model")
    for model in models:
        if model not in prices["models"]:
            raise InputError(f"unknown model {model!r}; known: {', '.join(prices['models'])}")
        if tier not in prices["models"][model]:
            raise InputError(f"model {model!r} has no {tier} tier in the price table")
    before = bill(prices, usage_by_model, tier, "before", storage)
    after = bill(prices, usage_by_model, tier, "after", storage)
    if before is None or after is None:
        raise InputError(f"no cache storage price for {models[0]!r} in the price table")

    totals = {k: sum(u[k] for u in usage_by_model.values()) for k in USAGE_KEYS}
    single = models[0] if len(models) == 1 else None
    candidates = []
    if tier == "standard":
        label = f"{single} (batch)" if single else "same models (batch)"
        candidates.append((label, single, "batch", usage_by_model))
    names = prices.get("alternatives")
    for name in prices["models"] if names is None else names:
        if name != single:
            candidates.append((f"{name} ({tier})", name, tier, {name: totals}))

    priced, unavailable = [], []
    for label, model, alt_tier, usage in candidates:
        result = bill(prices, usage, alt_tier, "after", storage)
        if result is None:
            no_tier = any(alt_tier not in prices["models"][m] for m in usage)
            reason = f"no {alt_tier} tier" if no_tier else "no cache storage price"
            unavailable.append({"name": label, "reason": reason})
            continue
        savings = after["total"] - result["total"]
        priced.append({
            "name": label, "model": model, "tier": alt_tier,
            "after_usd": result["total"],
            "savings_usd": savings,
            "savings_pct": percent(savings, after["total"]),
        })
    priced.sort(key=lambda a: (a["after_usd"], a["name"]))
    for rank, alternative in enumerate(priced, 1):
        alternative["rank"] = rank

    delta = after["total"] - before["total"]
    cliff = datetime.date.fromisoformat(prices["cliff_date"])
    return {
        "tier": tier,
        "models": models,
        "usage": {
            "input_tokens": totals["input"],
            "output_tokens": totals["output"],
            "cached_tokens": totals["cached"],
            "cache_storage_token_hours": storage,
        },
        "cliff_date": cliff.isoformat(),
        "before_through": (cliff - datetime.timedelta(days=1)).isoformat(),
        "before": before,
        "after": after,
        "delta_usd": delta,
        "delta_pct": percent(delta, before["total"]),
        "alternatives": priced,
        "unavailable": unavailable,
        "source": prices["source"],
        "checked": prices["checked"],
        "notes": [EQUAL_TOKENS_NOTE],
    }


def gate_passes(result, threshold):
    if result["delta_pct"] is None:  # old bill is zero: any rise is unbounded
        return result["delta_usd"] <= 0
    return result["delta_pct"] <= threshold


# ---------------------------------------------------------------- output

def money(value):
    sign = "-" if value < 0 else ""
    value = abs(value)
    places = 2 if value == 0 or value >= 1 else 6
    return f"{sign}${value:,.{places}f}"


def signed_money(value):
    return ("+" if value > 0 else "") + money(value)


def signed_pct(value):
    return "n/a" if value is None else f"{value:+.1f}%"


def versus(alternative):
    saving = alternative["savings_usd"]
    if saving == 0:
        return "same cost"
    pct = alternative["savings_pct"]
    suffix = "" if pct is None else f" ({abs(pct):.1f}%)"
    if saving > 0:
        return f"saves {money(saving)}{suffix}"
    return f"costs {money(-saving)}{suffix} more"


def usage_line(usage):
    text = (f"{usage['input_tokens']:,} input tokens ({usage['cached_tokens']:,} of them cached), "
            f"{usage['output_tokens']:,} output tokens")
    if usage["cache_storage_token_hours"]:
        text += f", {usage['cache_storage_token_hours']:,} cache storage token-hours"
    return text


def table(headers, rows, right):
    widths = [max(len(str(r[i])) for r in [headers] + rows) for i in range(len(headers))]

    def line(row):
        return "  ".join(
            str(c).rjust(w) if i in right else str(c).ljust(w)
            for i, (c, w) in enumerate(zip(row, widths))
        ).rstrip()

    return "\n".join([line(headers), line(["-" * w for w in widths])] + [line(r) for r in rows])


def render_text(result):
    out = []
    if result["demo_data"]:
        out.append("*** DEMO DATA: invented usage, not a real bill ***")
    out.append(f"LLM price cliff: {', '.join(result['models'])} ({result['tier']})")
    out.append(f"Usage: {usage_line(result['usage'])}")
    out.append("")
    labels = (("input", "Uncached input"), ("cached", "Cached input"),
              ("output", "Output"), ("storage", "Cache storage"), ("total", "TOTAL"))
    rows = [[label, money(result["before"][key]), money(result["after"][key])]
            for key, label in labels]
    headers = ["", f"through {result['before_through']}", f"from {result['cliff_date']}"]
    out.append(table(headers, rows, {1, 2}))
    out.append(f"\nChange: {signed_money(result['delta_usd'])} ({signed_pct(result['delta_pct'])})")
    if result["alternatives"]:
        out.append(f"\nAlternatives at prices from {result['cliff_date']}, cheapest first:")
        rows = [[a["rank"], a["name"], money(a["after_usd"]), versus(a)]
                for a in result["alternatives"]]
        out.append(table(["#", "Option", "Bill", "Against staying"], rows, {0, 2}))
    for item in result["unavailable"]:
        out.append(f"Not compared: {item['name']}: {item['reason']}")
    out.append("")
    out.extend(f"Note: {note}" for note in result["notes"])
    out.append(f"Source: {result['source']} (checked {result['checked']})")
    gate = result["gate"]
    if gate:
        out.append(f"Gate: {'PASS' if gate['passed'] else 'FAIL'} "
                   f"(change {signed_pct(result['delta_pct'])}, limit {gate['threshold_pct']}%)")
    return "\n".join(out)


def jsonable(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [jsonable(v) for v in value]
    return value


CSS = """
*{box-sizing:border-box}
body{margin:0;background:#0d0c0a;color:#eee8da;font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:880px;margin:0 auto;padding:32px 24px}
h1{color:#e8bd4f;font-size:28px;line-height:1.25;margin:0 0 6px}
h2{color:#e8bd4f;font-size:18px;margin:28px 0 10px}
p{margin:6px 0}
.muted{color:#a89f8b;font-size:13px;overflow-wrap:anywhere}
.demo{display:inline-block;border:1px dashed #e8bd4f;color:#e8bd4f;border-radius:6px;padding:4px 12px;font-weight:700;margin:10px 0}
.cards{display:flex;flex-wrap:wrap;gap:14px;margin-top:18px}
.card{flex:1 1 220px;background:#171510;border:1px solid #383224;border-radius:12px;padding:16px 18px}
.card.after{border-color:#e8bd4f}
.card span{display:block;color:#a89f8b;font-size:13px}
.card strong{display:block;font-size:30px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.card.after strong,.card.change strong{color:#e8bd4f}
.scroll{overflow-x:auto}
table{width:100%;border-collapse:collapse;background:#171510}
th,td{text-align:left;padding:10px 12px;border-bottom:1px solid #383224}
th{color:#a89f8b;font-size:13px;font-weight:600}
.num{text-align:right;font-variant-numeric:tabular-nums}
"""


def render_html(result):
    def e(value):
        return html.escape(str(value))

    title = f"LLM price cliff: {', '.join(result['models'])} ({result['tier']})"
    demo = ('<div class="demo">DEMO DATA: invented usage, not a real bill</div>'
            if result["demo_data"] else "")
    cards = "".join(
        f'<div class="card {kind}"><span>{e(label)}</span><strong>{e(big)}</strong>'
        f"<span>{e(small)}</span></div>"
        for kind, label, big, small in (
            ("before", f"Through {result['before_through']}",
             money(result["before"]["total"]), "bill at old prices"),
            ("after", f"From {result['cliff_date']}",
             money(result["after"]["total"]), "same usage, new prices"),
            ("change", "Change",
             signed_money(result["delta_usd"]), signed_pct(result["delta_pct"])),
        )
    )
    rows = "".join(
        f'<tr><td>{a["rank"]}</td><td>{e(a["name"])}</td>'
        f'<td class="num">{e(money(a["after_usd"]))}</td><td class="num">{e(versus(a))}</td></tr>'
        for a in result["alternatives"]
    )
    alternatives = (
        f"<h2>Alternatives at prices from {e(result['cliff_date'])}</h2>"
        '<div class="scroll"><table><thead><tr><th>#</th><th>Option</th><th class="num">Bill</th>'
        f'<th class="num">Against staying</th></tr></thead><tbody>{rows}</tbody></table></div>'
    ) if rows else ""
    skipped = "".join(
        f'<p class="muted">Not compared: {e(u["name"])}: {e(u["reason"])}</p>'
        for u in result["unavailable"])
    notes = "".join(f'<p class="muted">{e(n)}</p>' for n in result["notes"])
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{e(title)}</title><style>{CSS}</style></head><body><main>"
        f'<h1>{e(title)}</h1><p class="muted">{e(usage_line(result["usage"]))}</p>{demo}'
        f'<div class="cards">{cards}</div>{alternatives}{skipped}{notes}'
        f'<p class="muted">Source: {e(result["source"])} (checked {e(result["checked"])})</p>'
        "</main></body></html>\n"
    )


# ---------------------------------------------------------------- CLI

def build_parser():
    parser = argparse.ArgumentParser(
        prog="pricecliff.py",
        description="Compare an LLM API bill before and after a dated price change.",
        epilog="Give exactly one of: token flags, --usage-csv, or --demo. "
               "Exit status: 0 ok, 1 --fail-on-increase-pct exceeded, 2 invalid input.",
    )
    usage = parser.add_argument_group("usage")
    usage.add_argument("--input-tokens", metavar="N", help="all input tokens, cached included")
    usage.add_argument("--output-tokens", metavar="N", help="output tokens")
    usage.add_argument("--cached-tokens", metavar="N", help="cached part of the input (default 0)")
    usage.add_argument("--usage-csv", metavar="FILE",
                       help=f"CSV with columns {','.join(CSV_COLUMNS)}")
    usage.add_argument("--demo", action="store_true", help="use built-in demo data")
    usage.add_argument("--cache-storage-token-hours", metavar="N",
                       help="cached tokens multiplied by hours stored (default 0)")
    parser.add_argument("--model", help="model to price (default: the price file's default_model; "
                                        "with --usage-csv, keep only this model's rows)")
    parser.add_argument("--tier", choices=TIERS, default="standard", help="default: standard")
    parser.add_argument("--prices", metavar="FILE", default=DEFAULT_PRICES,
                        help="price table JSON (default: built-in prices.json)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--html", metavar="FILE", help="also write a self-contained HTML report")
    parser.add_argument("--fail-on-increase-pct", metavar="N",
                        help="exit 1 if the bill rises by more than N percent")
    return parser


def collect_usage(args, prices):
    flags = (args.input_tokens, args.output_tokens, args.cached_tokens)
    modes = [any(f is not None for f in flags), args.usage_csv is not None, args.demo]
    if sum(modes) != 1:
        raise InputError("give exactly one of: --input-tokens/--output-tokens, --usage-csv, or --demo")
    if args.usage_csv is not None:
        usage = read_usage_csv(args.usage_csv)
        if args.model is not None:
            if args.model not in usage:
                raise InputError(f"{args.usage_csv} has no rows for model {args.model!r}")
            usage = {args.model: usage[args.model]}
        return "csv", usage
    model = args.model if args.model is not None else prices.get("default_model")
    if model is None:
        raise InputError("this price file has no default_model; pass --model")
    if args.demo:
        return "demo", {model: dict(DEMO_USAGE)}
    if args.input_tokens is None or args.output_tokens is None:
        raise InputError("--input-tokens and --output-tokens are both required")
    cached = "0" if args.cached_tokens is None else args.cached_tokens
    usage = {
        "input": parse_count(args.input_tokens, "--input-tokens"),
        "output": parse_count(args.output_tokens, "--output-tokens"),
        "cached": parse_count(cached, "--cached-tokens"),
    }
    check_cached(usage, "--cached-tokens")
    return "flags", {model: usage}


def parse_threshold(text):
    if text is None:
        return None
    try:
        threshold = Decimal(text)
    except InvalidOperation:
        threshold = None
    if threshold is None or not threshold.is_finite():
        raise InputError("--fail-on-increase-pct must be a number")
    return threshold


def run(args):
    threshold = parse_threshold(args.fail_on_increase_pct)
    hours = args.cache_storage_token_hours
    storage = parse_count("0" if hours is None else hours, "--cache-storage-token-hours")
    prices = load_prices(args.prices)
    mode, usage = collect_usage(args, prices)
    result = analyze(prices, usage, args.tier, storage)
    result["input_mode"] = mode
    result["demo_data"] = mode == "demo"
    result["gate"] = None if threshold is None else {
        "threshold_pct": threshold, "passed": gate_passes(result, threshold)}

    if args.html:
        try:
            Path(args.html).write_text(render_html(result), encoding="utf-8")
        except OSError as exc:
            raise InputError(f"cannot write {args.html}: {exc.strerror}") from None
        print(f"HTML report written to {args.html}", file=sys.stderr)
    print(json.dumps(jsonable(result), indent=2) if args.json else render_text(result))
    return EXIT_GATE if result["gate"] and not result["gate"]["passed"] else EXIT_OK


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except InputError as exc:
        print(f"pricecliff: error: {exc}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
