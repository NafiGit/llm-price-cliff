# llm-price-cliff

LLM API prices can change on a fixed date. Your code and traffic stay the same and the bill does not. In the built-in table, Gemini 3.8 Flash and 3.6 Flash Standard prices double on 2027-01-01: 2B input and 400M output tokens cost $3,000 through 2026-12-31 and $6,000 after.

`pricecliff.py` takes your token counts and shows the bill on both sides of the date and what other options would cost afterwards. It can also fail a CI job if the increase is too large. Python 3.8+, standard library only, no network calls.

## Usage

```sh
# Token counts (cached tokens are part of input tokens, not extra)
python3 pricecliff.py --input-tokens 2000000000 --output-tokens 400000000
python3 pricecliff.py --input-tokens 2e9 --output-tokens 4e8 --cached-tokens 6e8 \
  --cache-storage-token-hours 5e7

# A usage export
python3 pricecliff.py --usage-csv sample_usage.csv
python3 pricecliff.py --usage-csv sample_usage.csv --model gemini-3.8-flash --tier batch

# Demo data, JSON, HTML report
python3 pricecliff.py --demo
python3 pricecliff.py --demo --json
python3 pricecliff.py --demo --html report.html

# CI gate (this one exits 1: the sample bill rises by more than 25%)
python3 pricecliff.py --usage-csv sample_usage.csv --fail-on-increase-pct 25

# Tests
python3 -m unittest -v
```

`sample_usage.csv` and `--demo` are invented demo data.

**CSV input** needs the columns `model,input_tokens,output_tokens,cached_tokens`. Rows are summed per model and each model is priced at its own rates. Alternative models are priced on the combined token total. `--model` keeps only that model's rows. Cache storage hours can only be added when one model is being priced.

**Exit status:** `0` ok, `1` the increase is above `--fail-on-increase-pct` (equal to the limit passes), `2` invalid input.

## Built-in prices

USD per 1M tokens, listed as input / output / cached input. Source: <https://ai.google.dev/gemini-api/docs/pricing>, checked 2026-12-31.

| Model | Tier | Through 2026-12-31 | From 2027-01-01 |
|---|---|---|---|
| gemini-3.8-flash, gemini-3.6-flash | standard | 0.75 / 3.75 / 0.075 | 1.50 / 7.50 / 0.15 |
| gemini-3.8-flash, gemini-3.6-flash | batch | 0.375 / 1.875 / 0.0375 | 0.75 / 3.75 / 0.075 |
| gemini-helium | standard | 1.50 / 7.50 / 0.075 | same |
| gemini-helium | batch | 0.75 / 3.75 / 0.0375 | same |
| gemini-3.5-flash-lite | standard | 0.30 / 2.50 / 0.03 | same |
| gemini-3.5-flash-lite | batch | 0.15 / 1.25 / 0.015 | same |

Flash cache storage is $0.50 per 1M tokens per hour through 2026-12-31 and $1.00 from 2027-01-01. The table applies the same storage rate to the batch tier. Flex has the same token prices as Batch, so `--tier batch` also estimates Flex token costs.

"Same" means the table has no dated change for that model. The table has no storage rate for Helium or Flash-Lite, so they are left out of the comparison when you pass storage hours.

## Your own price table

`--prices FILE` replaces the built-in table, for any provider and any date. [prices.json](prices.json) is a full example.

```json
{
  "source": "https://provider.example/pricing",
  "checked": "2027-02-01",
  "cliff_date": "2027-03-01",
  "default_model": "my-model",
  "alternatives": ["my-small-model"],
  "models": {
    "my-model": {
      "standard": {
        "before": {"input": 1.0, "output": 4.0, "cached": 0.1, "storage": 0.5},
        "after":  {"input": 2.0, "output": 8.0, "cached": 0.2, "storage": 1.0}
      }
    },
    "my-small-model": {
      "standard": {
        "before": {"input": 0.2, "output": 1.0, "cached": 0.02},
        "after":  {"input": 0.2, "output": 1.0, "cached": 0.02}
      }
    }
  }
}
```

`cliff_date` is the first day of the new prices. Tiers are `standard` and `batch`. `storage`, `alternatives` and `default_model` are optional. Without `alternatives`, every other model in the file is compared.

## Limits

- Alternatives are compared at equal token counts. Models tokenize differently and may produce longer or shorter answers for the same task. The comparison says nothing about quality.
- Batch changes how you send requests and how long you wait for results. Check that your workload allows it.
- Prices change. Check the provider's pricing page before acting on a number.
- One cliff date per price file. Not modelled: free tiers, taxes, discounts, prompt-length or audio pricing, grounding and tool fees.
- The result is an estimate from the counts you give it, not an invoice. The calculation uses decimal arithmetic; JSON output writes amounts as floating-point numbers.

## Screenshots

![HTML report for the labelled demo workload, showing the December and January bills and ranked alternatives](demo-report.png)

![JSON output for the labelled demo workload, with the increase and alternatives as structured data](demo-json.png)
