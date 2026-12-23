# Search

Firecrawl's search calls a SearXNG-compatible endpoint. Ours is the **bridge**, which tries providers in order
(`SEARCH_ORDER` in `.env`) with a circuit breaker per provider:

| Provider | Cost | Notes |
|---|---|---|
| **Parallel** Search API (`fast` mode) | about $1 per 1,000 searches; $5 free credit each month with a card on file, plus any signup credit | Best snippets (often structured address, phone, hours). Optional. |
| **Ollama** web search | your Ollama plan's allowance (hourly and weekly limits) | Most often puts the official page first |
| **SearXNG** (local) | free | Good at obscure local businesses; noisiest; degrades under heavy volume |

- A rate-limit or quota error pauses that provider (30 min for Ollama's quota, 1 h for Parallel billing errors) and
  the next one answers. An empty result also falls through, because one Ollama failure mode returns success with no
  results when the quota is gone.
- Results are cached for 24 hours.
- **Date filter** (`tbs`: `qdr:d`, `qdr:w`, `qdr:m3`, `cdr:1,cd_min:12/01/2026`): applied by Parallel (exact start date)
  and SearXNG (rounded up to day, week, month or year). Ollama can't filter by date, so it is skipped. End dates are
  ignored.

## Blind quality test

The same 50 real agent queries (local businesses, venues, hotels) went to each provider. A separate model judged the
anonymised result lists from 0 to 3 without knowing which engine produced them.

| Provider | Mean score (0-3) |
|---|---|
| Ollama web search | 2.70 |
| Parallel (`fast`) | 2.58 |
| SearXNG, tuned as below | 2.28 |
| SearXNG, as first configured | 1.38 |

Re-scoring identical results varied by about 0.1, so Ollama and Parallel are close. Build your own query set from
your agents' logs and re-run it after changes.

## Parallel's budget, enforced on the server

Parallel is prepaid; turn auto-reload off so the provider itself stops at $0. On top of that, the bridge counts every
billed search in SQLite and skips Parallel for the rest of the month once this is used:

**free monthly credit + unexpired signup credit + `PARALLEL_PAID_CAP_USD` of card spend**

(set with `PARALLEL_FREE_MONTHLY_USD`, `PARALLEL_SIGNUP_USD`, `PARALLEL_SIGNUP_START`, `PARALLEL_SIGNUP_EXPIRES` and
`PARALLEL_PAID_CAP_USD`). This paces the spend: a big top-up can't be burned in one weekend of bulk jobs. The budget
shows on `/status`. Leave the key file empty to skip Parallel.

## SearXNG lessons

- From a single home IP, **Google, Qwant and Google CSE refuse**; DuckDuckGo shows CAPTCHAs and Brave rate-limits
  under agent volume; **Startpage and Mojeek are marked inactive upstream** (proof-of-work CAPTCHAs).
- A SearXNG update silently turned **Bing off by default** and made **Wikipedia need `general.contact_url`**. Quality
  collapsed with no errors. `searxng/settings.yml` enables the engines explicitly, and the smoke test checks they're
  loaded.
- **Yandex** (off-topic foreign results) and **Yahoo** (Bing underneath, so it double-counts Bing) are removed. The
  default language is set (change `default_lang` to yours), and the weights favour DuckDuckGo over Brave over Bing,
  because Bing from a home IP often matches only the first word.
- The limiter is off (private instance), the JSON format is on, and timeouts are short.
