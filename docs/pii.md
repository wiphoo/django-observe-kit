# PII Sanitization Reference

Observe Kit applies PII rules to data it handles for OpenTelemetry spans, Sentry events, the audit log, the logging request context, and the log records written by the [outputs it configures](#log-record-sanitization-logs-sink). It cannot recognise every secret: read [Known limitations](#known-limitations) before relying on it. Rules are defined in `src/observe_kit/pii_rules.py` and `src/observe_kit/conf.py`.

## Concepts

- **Level** — `NONE`, `BASIC`, or `SENSITIVE`. Controls *how aggressive* sanitization is.
- **Sink** — `logs`, `otel`, `sentry`, `audit`. Controls *where* a given level applies.
- **Field sets** — three categories: `DROP_HEADERS`, `MASK_FIELDS`, `HASH_FIELDS`. Each level activates a different combination.

You configure level per sink via `OBSERVE_KIT["PII_LEVELS"]`. You extend field sets via `OBSERVE_KIT["EXTRA_DROP_HEADERS"]`, `EXTRA_MASK_FIELDS`, `EXTRA_HASH_FIELDS`.

## Levels

| Level | What it does |
|---|---|
| `NONE` | No sanitization. Values pass through unchanged. |
| `BASIC` | Drops headers in `DROP_HEADERS`. Masks values whose key is in `MASK_FIELDS`. |
| `SENSITIVE` | All of `BASIC`, plus hashes values whose key is in `HASH_FIELDS`. |

Levels are case-insensitive in `OBSERVE_KIT` (e.g. `"basic"` works), but stored uppercase internally.

## Sinks and defaults

| Sink | Used by | Default level |
|---|---|---|
| `logs` | [Log records](#log-record-sanitization-logs-sink) on the outputs Observe Kit configures, and the headers and query params that `RequestContextMiddleware` stores in the request context. | `BASIC` |
| `otel` | The [spans Observe Kit writes](#span-sanitization-otel-sink): names, string attributes, exception events and status descriptions. | `BASIC` |
| `sentry` | The [log data](#log-data-in-sentry) Sentry builds from log records, and `before_send` scrubbing of Sentry events: request headers, `query_string` + `request.url` query, parsed body (`data`), the `user` object, application `extra`, and breadcrumb `data` (honouring `EXTRA_*` fields and [redacting by credential name](#data-you-attach-to-sentry-yourself)). `request.cookies` is redacted wholesale. At `SENSITIVE`, the client IP (`request.env.REMOTE_ADDR`, `user.ip_address`) is hashed. | `BASIC` |
| `audit` | `AuditLog` payload sanitization, including [credential redaction](#credential-redaction-otel-sentry-and-audit-sinks). | `BASIC` |

A custom `before_send` passed to `init_sentry()` does not replace this scrubbing. It runs before Observe Kit's event scrubbing, but it does not get the raw event: data built from log records has already had the [log cleaning](#log-data-in-sentry), and the Sentry SDK's own `EventScrubber` has already filtered the names it knows. Observe Kit has not scrubbed the rest yet. Whatever the hook returns is then scrubbed, credential names included. The SDK does not serialize what the hook returns, so Observe Kit copies it first, and the scrubbing does not change the objects you attached there. [What your hook may add](#what-your-before_send-hook-may-add) lists the types that are kept. Don't call `scrub_event()` inside it (hashed fields would be hashed twice). Returning `None` or a non-dict drops the event, as does an exception in the hook.

If Observe Kit cannot scrub an error event, it never sends that event. It sends a placeholder in its place, with the message `observe_kit: an error event could not be sanitized and was replaced by this one` and the fingerprint `observe_kit.sanitize_failure`. The placeholder holds only constants, the time, the `init_sentry()` environment and the event ID (a new one unless the ID is 32 hex characters), and the event's attachments are removed. A transaction or cron check-in that cannot be scrubbed is dropped. These failures, and a raising hook, are logged on `observe_kit.sentry.config.failures` as a warning with the exception type only (no message, traceback or event data), at most once a minute per process. Sentry ignores that logger, so the warning cannot create another event.

Defaults are defined in `observe_kit.conf.DEFAULT_PII_LEVELS`.

If `OBSERVE_KIT["PII_LEVELS"]` is set, it overrides per sink. If only `OBSERVE_KIT["PII_LEVEL"]` is set, it applies to every sink. Setting both means `PII_LEVELS` wins (see `ObserveKitSettings.effective_pii_levels`).

## Built-in field sets

From `observe_kit/conf.py`:

| Set | Members | Action at applicable level |
|---|---|---|
| `DROP_HEADERS` | `authorization`, `cookie`, `set-cookie`, `x-api-key`, `x-access-token`, `proxy-authorization`, `x-authorization`, `x-auth-token`, `x-token`, `x-api-token`, `x-vault-token`, `x-secret`, `x-csrftoken`, `x-csrf-token`, `x-xsrf-token`, `x-hub-signature`, `x-hub-signature-256`, `stripe-signature`, `x-slack-signature`, `api-key`, `x-gitlab-token`, `x-telegram-bot-api-secret-token` | Removed from the mapping at `BASIC` and `SENSITIVE`. |
| `MASK_FIELDS` | `email`, `phone` | Replaced with a masked value at `BASIC` and `SENSITIVE`. |
| `HASH_FIELDS` | `user-agent`, `ip` | Replaced with `sha256(salt + value)` at `SENSITIVE` only. |

Keys are matched **case-insensitively**.

## Action matrix

For a key/value pair where the key falls into a built-in set:

| Key category | Level `NONE` | Level `BASIC` | Level `SENSITIVE` |
|---|---|---|---|
| In `DROP_HEADERS` | pass through | **dropped** | **dropped** |
| In `MASK_FIELDS` | pass through | **masked** | **masked** |
| In `HASH_FIELDS` | pass through | pass through | **hashed (salted SHA-256)** |
| Other key | pass through | pass through | pass through |

## Masking & hashing details

- **Masking** (`_mask_value` in `pii_rules.py`):
  - If value contains `@`: keeps the first character of the local part, then `***@<domain>`. Example: `alice@example.com` → `a***@example.com`.
  - Otherwise: first two characters + `***`. Example: `5551234567` → `55***`. Short values (≤2 chars) become `***`.
- **Hashing** (`_hash_value` in `pii_rules.py`): `sha256((PII_HASH_SALT + value).utf-8).hexdigest()`. Set `OBSERVE_KIT["PII_HASH_SALT"]` per-environment to a non-empty secret to make hashes unstable across environments and resist rainbow tables.

> **Do not put credentials such as `password`, `token` or `client_secret` in `EXTRA_HASH_FIELDS`.** The hash is one fast, salted SHA-256, meant for pseudonymisation, not for protecting secrets: anyone who has the salt can test guesses against it, and with an empty `PII_HASH_SALT` (the default) anyone who sees the hash can. What such a rule does depends on the level and on whether the name is on the [credential redaction list](#credential-redaction-otel-sentry-and-audit-sinks):
>
> - **At `SENSITIVE`**, a listed name is hashed instead of redacted in the `sentry` and `audit` sinks, in [log records](#log-record-sanitization-logs-sink) and in URL queries in `otel` span text such as exception messages (the `otel` attribute `http.target` keeps `REDACTED`). A name that is not listed is stored or sent as the guessable hash.
> - **At `BASIC`**, nothing is hashed. Listed names are still redacted where redaction applies, but the rule gives a name that is not listed no protection: it stays raw.
>
> To remove a credential, use `EXTRA_DROP_HEADERS`.

## Credential redaction (`otel`, `sentry` and `audit` sinks)

At any level above `NONE`, the `otel` and `sentry` sinks redact the values of credential-style **query keys** by default (`observe_kit.conf.QUERY_SECRET_KEYS`, matched case-insensitively): `token`, `password`, `passwd`, `secret`, `api_key`, `apikey`, `access_token`, `refresh_token`, `signature`, `sig`, `code`, `session`, `key`, `x-amz-signature`, `x-amz-credential`, `x-amz-security-token`, `awsaccesskeyid`, `x-goog-signature`, `password1`, `password2`, `old_password`, `new_password1`, `new_password2`, `csrfmiddlewaretoken`, `client_secret`, `id_token`, `user_password`, `db_password`, `email_host_password`, `secret_key`, `private_key`, `auth_token`, `aws_secret_access_key`, `aws_session_token`, `passphrase`, `jwt`. The key is kept and the value becomes `REDACTED`.

- **`otel`** applies this to the server span `http.target` attribute, and to URLs and paths with a query in the other [span text](#span-sanitization-otel-sink) Observe Kit writes.
- **`sentry`** applies this wherever the event carries a query: `request.url`, `query_string` (string, dict, pair list), `QUERY_STRING` and URI entries in `request.env`, URL-valued headers (`Referer`, ...), spans, the transaction name, breadcrumbs, URLs in messages and exception values, URL-encoded form bodies, and percent-encoded or nested redirect URLs. URL fragments that look like a query (`#access_token=...`, including `http.fragment` / `url.fragment` data) are redacted wholesale.
- **`sentry` request bodies** (`request.data` as a parsed dict or pair list, or a JSON string, nested at any depth) replace the value with `[Filtered]`, but only for the unambiguous subset `BODY_SECRET_KEYS`: the list above **without** `code`, `key`, `session` and `sig`, which are usually ordinary data in a body. A URL-encoded string body is treated as a query and uses the full list. In data attached to a Sentry event, including a parsed request body, the item after a listed name in a list or tuple is replaced too (see [Data you attach to Sentry yourself](#data-you-attach-to-sentry-yourself)). A string value in a request body, parsed or a JSON string, is replaced as a whole with `[Filtered]` when it names a listed credential as a key, so text that a user typed into a form field can be replaced too.
- **`audit`** applies the same `BODY_SECRET_KEYS` subset to the `extra`, `before` and `after` payloads of `audit()`. A value under a listed name is stored as `[Filtered]`, whatever its type (a whole nested structure included), at any depth in dicts, lists and tuples, and in `[key, value]` pair lists under a [known databag key](#body-sanitization). Names are matched exactly but case-insensitively; empty strings and `None` are kept. It does not look inside string values.
- **`sentry` data the application attaches** (`extra`, `contexts`, `user`, `tags`, breadcrumb `data`, span data and tags, `logentry.params` and stack-frame variables) gets the same `BODY_SECRET_KEYS` rule as `audit` below, with the same `[Filtered]` value. See [data you attach to Sentry yourself](#data-you-attach-to-sentry-yourself).
- **Free text** (the `otel` and `sentry` sinks, and [log records](#log-record-sanitization-logs-sink)) also gets `name=value` and `?name=value` redacted outside URL queries, such as `rejected token=...` in an exception message. In Sentry events this is not every string: it covers messages, exception values, the transaction name, breadcrumb messages, span descriptions, [log data](#log-data-in-sentry), and any string under a `message`, `formatted`, `value` or `params` key. A string in [data you attach](#data-you-attach-to-sentry-yourself) or in a stack-frame variable that names a listed credential as a key is replaced as a whole with `[Filtered]`; other such strings are sent as is. This uses `BODY_SECRET_KEYS` only (see below), so `code=404`, `key=...`, `session=...` and `sig=...` are kept. The name must start the text or follow a space or one of `( [ { " ' , ; : ? &`, with no space around `=`. A quoted value is redacted up to its closing quote; any other value, also after a quote that is never closed, ends at a space, `&`, a quote, `<`, `>` or the next listed `name=`, minus trailing `, ; : . ) ] }`. Names may also follow `)`, `]`, `}` or `|`. An unquoted `?name=` or `&name=` pair of a URL or path query is left to the URL scrubbing, where operator rules apply. Empty values, `None`, `null`, `?`, `***`, format placeholders such as `%s` and `{token}`, `REDACTED` and `[Filtered]` are kept. It is text matching: harmless text of that shape is redacted too, such as `login(token=token)` in a stack trace source line. `EXTRA_*` rules do not change it: the value becomes `REDACTED`.
- **Other written forms in free text** (the same outputs and places) also have the value after a listed name from `BODY_SECRET_KEYS` or `DROP_HEADERS` replaced with `REDACTED`, in place. The name may be followed by `:` or `=>`, or by `=` with a space on either side (`token: x`, `token = x`, `'password' => 'x'`); it may be quoted, also with backslash-escaped quotes (`"token": "x"`, `'token': 'x'`); it may follow one or two hyphens (`--password=x`, `--password = x`, `--password x`). After a listed name, a first word `Bearer`, `Basic` or `Negotiate` stays and the word after it is the one redacted (`Authorization: Bearer REDACTED`, `token: Bearer REDACTED`, `password: basic REDACTED`). After `Authorization:` (also `Proxy-Authorization:` and `X-Authorization:`) `Token` and `ApiKey` are scheme words too, and in `Authorization: Digest ...` the `username`, `response` and `cnonce` values are redacted (also as `username*`); if a comma after a parameter is followed by text that is not a parameter, the rest of the line is redacted. After those three header names any other first word that is followed by more text on the line is not a known scheme, and the rest of the line is redacted with it (`Authorization: DPoP abc` becomes `Authorization: REDACTED`). Header names such as `x-api-key` are also redacted as `x-api-key=x`. A quoted value is redacted up to its closing quote, where an escaped quote, a quote directly before a letter, digit or `_`, and a quote right after a backslash do not close it (to the end of the line when the quote is never closed). A value inside backslash-escaped quotes (`\"a'b\"`, as in JSON that is itself JSON-encoded) is redacted up to the matching escaped quote, with the same number of backslashes. Any other value ends at a space or tab, a line break, a quote, `<` or `>`, at a backslash that is followed by a quote, or at a `,` or `;` that is followed by `[` or `{`, minus trailing `, ; : . ) ] }`. A `cookie` or `set-cookie` value that does not start with a quote or backslash ends at the end of the line. A value that starts with `(` keeps up to eight of them and the word after them is redacted: `password: (x)` becomes `password: (REDACTED)`; with more, the rest of the line is redacted. A value that starts with `[` or `{` is redacted whole, through its matching close, with quoted strings inside read as strings: `"token": {"a": "b"}` becomes `"token": REDACTED`. When it is not closed on the line, is nested more than 32 levels or is longer than 4,096 characters, the rest of the line is redacted. Text glued to the close is part of the value, including `&other=1` and `@example.com` (`token: [1,2]&other=1` becomes `token: REDACTED`), except that a `,` or `;` followed by `[` or `{` ends it, so `{"token": [1]},{"x": 1}` keeps its `,{`. Text after a blank is kept: `token: {"a": 1} {"b": 2}` becomes `token: REDACTED {"b": 2}`. A container is read only on its own line, so one that spans lines is redacted on its first line only. The values listed above as kept are kept here too, `{token}` included. The name must not follow a letter, digit, `_`, `.` or `-` (a leading `--` or `-` for an option aside), and the value is looked for on the same line. A `?name=` or `&name=` pair of a URL or path query stays with the URL scrubbing. It is text matching, so the word after a name in ordinary text is redacted too: `password: required` becomes `password: REDACTED`, `Invalid password: too short` becomes `Invalid password: REDACTED short`, and `def f(token: str)` in a stack trace source line becomes `def f(token: REDACTED)`. `EXTRA_*` rules do not change it. A string in data you attach keeps the [whole-text replacement](#data-you-attach-to-sentry-yourself).
  - **It never shows more than the URL scrubbing alone.** This redaction runs first, and replacing a value can remove a `?`, `#` or `//` that the URL scrubbing goes by. So when it changes a string, the URL scrubbing also runs on the original string, and a word that run does not show becomes `REDACTED` in the result too. A word here is a run of letters and digits, and percent-encoding is decoded before comparing; punctuation is not compared. Such text can lose more than the secrets, including parameter names: `api_key=a#xtoken=b&x&key=c;` becomes `api_key=REDACTED&REDACTED&key=REDACTED;`. `EXTRA_*` rules apply in both runs; each hashes the original value, never a hash. Scrubbing such a string costs about two passes.
- **Operator rules win in `audit`, most `otel` span text, and Sentry data that is not built from a log record.** If an `EXTRA_DROP_HEADERS`, `EXTRA_MASK_FIELDS` or active (`SENSITIVE` only) `EXTRA_HASH_FIELDS` rule matches the key, that rule is applied instead of the redaction. Both can be weaker than it: a mask keeps the first two characters, and a hash can be guessed. In Sentry this covers URL queries in, for example, `request.url`, `query_string`, `capture_message` text, exception values, and breadcrumbs and `extra` you add yourself. For a value that the Sentry SDK's own `EventScrubber` has already replaced (such as a top-level `password` or `private_key` in `extra` or request data), the mask or hash is of the text `[Filtered]` (a mask gives `[F***`; at `BASIC`, where a hash rule is not active, the value stays `[Filtered]`).
  - **URLs in Sentry log data behave differently.** In log messages, `%` arguments, log `extra` strings and breadcrumbs made from log calls, the query value of a listed name was shown as `REDACTED` under a mask rule, and under a `SENSITIVE` hash rule as `REDACTED` (Sentry level `BASIC`) or as the salted hash of the text `REDACTED` (Sentry level `SENSITIVE`), not of the secret.
  - **Names in `DROP_HEADERS` are removed, whatever the mask or hash rules say.** An `EXTRA_MASK_FIELDS` or `EXTRA_HASH_FIELDS` rule for one of them, such as `x-token` or `stripe-signature`, has no effect, as for `authorization`: the key and value are removed in `audit`, log records and Sentry data. A mask or hash rule for a name on the credential list, such as `password1` or `client_secret`, is still applied instead of `[Filtered]`. Built-in names cannot be switched off one by one; the `EXTRA_*` settings only add names.
  - In the `otel` attribute `http.target`, names on the list stay `REDACTED` whatever the mask or hash rules say, and `EXTRA_DROP_HEADERS` extends the list. That does **not** hold for URL queries elsewhere in span text (such as exception messages and stack traces), or in the free text of [log records](#log-record-sanitization-logs-sink) on the console and OpenTelemetry outputs: there an `EXTRA_MASK_FIELDS` rule (also at `BASIC`), or at `SENSITIVE` an `EXTRA_HASH_FIELDS` rule, for a listed name replaces `REDACTED`. For example, with `EXTRA_MASK_FIELDS=["password"]` the console writes `?password=ab%2A%2A%2A`, which keeps the first two characters.
- At `NONE` Observe Kit redacts nothing, and `EXTRA_*` rules do not apply either.
- [Log records](#log-record-sanitization-logs-sink) use both lists in their own way. The headers and query params kept in the request context get **no credential redaction**.

## Span sanitization (`otel` sink)

At `BASIC` (the default) and `SENSITIVE`, Observe Kit cleans what **it** writes to spans: span names (including DRF renames), the string attributes it sets (such as `url.path`, `http.target`, `http.path`, `http.route`, `server.address`, `tenant.id` and `enduser.id`), exception events (type, message and the rendered stack trace) and status descriptions, on its request spans and Wagtail hook spans.

- Emails (also percent-encoded) are masked, credential query values in URLs and paths (the [credential list](#credential-redaction-otel-sentry-and-audit-sinks)) become `REDACTED`, and `user:password@` in a URL is replaced by `[Filtered]@`. `http.target` query parameters also get the field rules.
- [Credential values in free text](#credential-redaction-otel-sentry-and-audit-sinks) are redacted too, in the written forms described there.
- A value that cannot be sanitized is exported as `[Filtered]`.
- Lone surrogate characters (such as `\ud800`) become U+FFFD, at every level including `NONE`: one in a span name or status description would fail the export of its whole batch.
- Only the exported copy changes: your code still receives the original exception.
- `PII_LEVELS["otel"] = "NONE"` turns it off, except for the surrogate replacement.

This is a safety net: read the [tracing limitations](#tracing).

## Log record sanitization (`logs` sink)

At `BASIC` (the default) and `SENSITIVE`, Observe Kit sanitizes each log record on the two outputs it configures:

- the JSON formatter `observe_kit.logging.config.RequestFormatter`, used by the console handler of `configure_logging()`;
- the OpenTelemetry log handler added by `init_tracing()`.

Each output works on a copy. The record, your `extra` objects and your arguments are not modified, and other handlers receive the original. What happens on these two outputs:

- **`extra` fields and dict messages** get the field rules (built-in and `EXTRA_*`): for example `authorization` and `cookie` are removed, `email` and `phone` masked, and `ip` and `user-agent` hashed at `SENSITIVE`. Values under a `BODY_SECRET_KEYS` name (the [credential list](#credential-redaction-otel-sentry-and-audit-sinks) without `code`, `key`, `session` and `sig`) become `[Filtered]`, unless an active operator rule for that name applies instead. An inactive `EXTRA_HASH_FIELDS` rule (at `BASIC`) does not turn redaction off.
- **Containers are opened** so that the rules see inside: mappings, sequences, sets, dict views, named tuples and dataclasses (every field except `field(repr=False)` ones). The same rules apply to containers passed as `%` arguments. In `request.META`-style keys, `HTTP_*` also matches its header name, `*_COOKIE` and `cookies` keys are removed, and `QUERY_STRING` is scrubbed as a query. Other objects are written as their `str()`, on both outputs.
- **Free text** (the formatted message, `extra` strings and keys, exception text and stack info) only has emails masked, URLs scrubbed and [credential values in the written forms described there](#credential-redaction-otel-sentry-and-audit-sinks) redacted: credential query values in URLs (the full list, including `code`, `key`, `session` and `sig`) become `REDACTED`, and `user:password@` is removed.
- **The `request` extra** that Django attaches to 4xx/5xx records (`django.request`, `django.security.*`) is written as `<METHOD path>`, without the query string, on these two outputs and in [Sentry](#log-data-in-sentry). This happens at every level, `NONE` included, because the request's `repr()` carries the full query string. Only an `HttpRequest` (or a DRF `Request`, unwrapped through `._request`) under the top-level `request` key is reduced; see the [limits](#log-records). The path is written as is, so a secret inside the path is not masked at `NONE`. The `django.server` (`runserver`) message text still carries the query.
- **Format changes:** the message is formatted before sanitizing, so the sanitized record has no `args`. In OpenTelemetry export, `exc_info` is replaced by sanitized `exception.type`, `exception.message` and `exception.stacktrace` attributes. `bytes` are written as text, and a rewritten URL query is re-encoded.
- **Failures:** a record that cannot be sanitized (for example a bad format string) is replaced by `[Filtered] observe_kit: log record could not be sanitized` with only the logger, level and source location. Its `extra` and request fields, such as `trace_id`, are not written.

In OpenTelemetry export, lone surrogate characters become U+FFFD at every level, including `NONE`: one in a message or `%` argument would fail the export of its whole batch. The console output writes them as JSON escapes. To do this, dict keys in an exported dict message are written as strings (colliding keys are numbered). A value this cannot walk, such as extremely deep nesting, is left unchanged.

`PII_LEVELS["logs"] = "NONE"` turns this off for these two outputs (not for [Sentry](#log-data-in-sentry), the surrogate replacement or the `request` extra reduction). Read the [limits](#log-records) before relying on it.

The OpenTelemetry log handler also skips records logged while the SDK is calling an exporter (HTTP or gRPC, logs or traces), such as `urllib3` request lines and exporter errors; exporting them caused an endless export loop. Other handlers still receive them. The cost: anything else logged on the exporting thread during that call (for example by a custom exporter or a `requests` hook), or while other code has set OpenTelemetry's instrumentation-suppression flag, is not exported through this handler either. This relies on a private OpenTelemetry context key; if it cannot be imported, the handler skips every record from the `opentelemetry`, `urllib3`, `requests` and `grpc` loggers instead.

It also skips records logged on the thread `sentry-sdk` sends from (`sentry-sdk.BackgroundWorker`), such as its `urllib3` `DEBUG` lines. Exporting those caused an indirect loop with the root level at `DEBUG`: a failed export became a Sentry event, and exporting what sending it logged failed again. Other handlers still receive these records. Export errors, like your application's errors, still reach Sentry, so a failing collector can still use Sentry quota while your application produces telemetry. The skip relies on that thread name: it does not cover the SDK's experimental async transport or a transport that sends from another thread. Spans that other instrumentation (for example of `urllib3`) creates for Sentry's requests are not covered either; we did not test that.

## Log data in Sentry

The Sentry SDK builds breadcrumbs and events from the **original** log record, not from your console output. Unless the Sentry level is `NONE`, the client set up by `init_sentry()` applies the log record rules to them before the Sentry scrubbing (at `NONE` only the `request` extra is reduced to `<METHOD path>`, in event `extra` and breadcrumb `data`; nothing else is scrubbed):

- **What:** breadcrumb `message` and `data`, and a log event's `logentry` and `extra`.
- **Level:** the stricter of the `logs` and `sentry` levels. `logs: NONE` leaves the console raw but not Sentry. `sentry: NONE` is a full opt-out: log data is sent raw, except that a `request` extra is still reduced to `<METHOD path>`.
- **`before_send`** sees this data already cleaned; `hint["log_record"]` is still the original record.
- **Grouping:** `logentry.message` stays the `%` template. `logentry.params` is sent only when every argument is a plain JSON value (exact `str`, `int`, `float`, `bool` or `None`, and `dict` with `str` keys, `list` or `tuple` of these), and is also left out when cleaning is seen to change the message or an argument.
- **A value that raises** while being cleaned (for example in a repr processor you added with `add_global_repr_processor`, or in a tuple subclass's `_fields` property) is sent as `[Filtered]`; the rest of the record is kept. This does not cover a bad format string, or an error while the field rules open a `%` argument: those still replace the whole record with the [placeholder](#log-record-sanitization-logs-sink).
- **A name that cannot be shown:** in a `[name, value]` pair whose name is a `str` or `bytes` subclass, an enum or a lazy string, or whose name fails while being cleaned, the value is also sent as `[Filtered]` if the shown text does not contain the name, as for a dictionary key. In a list of pairs, an entry that fails, or a list or tuple that is shown as text, is sent as a redacted pair, so the rules still apply to the other pairs.
- If cleaning a breadcrumb or event raises any other error, it is dropped rather than sent raw.
- **Unsupported `sentry-sdk`:** the cleaning relies on internals of the SDK's serializer. If one it checks for is missing or has changed type, log events and breadcrumbs are still sent, but the message becomes `[Filtered] observe_kit: log data withheld, unsupported sentry-sdk` (so these events group together by message), breadcrumbs have no `data`, and log events have no `extra` at all, including what you added with `set_extra`. Exception data is not affected. One warning per process is logged on `observe_kit.sentry.sdk_drift`, a logger the Sentry logging integration is told to ignore. This check cannot see a release that changes how the serializer **behaves**; our tests check that only against the version they run with.

Limits:

- **The [log record gaps](#log-records) apply here too.**
- **Do not rely on `__repr__`, `__str__` or `__sentry_repr__` to hide a secret.** `%s`, and an object that is not a container logged as the message, call `str()`, as `logging` and the plain SDK do: an object whose `__str__` shows a secret sends it. In `extra` and breadcrumb data an object the SDK does not walk is shown by its `__sentry_repr__` or `repr()`, not its `str()` or fields, and then scrubbed as text. A `datetime`, including a subclass, is sent as the time, as the SDK does. The SDK's nesting limits are followed, and past them `__sentry_repr__` is not used. A secret that the shown text prints is sent unless the text scrubbing catches it. That includes an object whose `__str__` masks a token while its `__repr__` shows it: in `extra` the `repr` is sent, as the plain SDK does.
- **Some objects become `[Filtered]` as a whole.** The log rules look inside objects such as dataclasses. If a rule would change something there (for example a `password` or email field), or the object cannot be checked completely (for example it holds an unevaluated `QuerySet`), the whole object is sent as `[Filtered]`. Only the first 10 entries of each container, and of `extra` and breadcrumb data themselves, are sent, as the SDK does.
- **The console and OpenTelemetry outputs show more.** They expand dataclasses field by field (except `field(repr=False)`) and write other objects with `str()`, whatever a custom `__repr__` or `__sentry_repr__` hides.
- **A top-level `bytes` key** (`extra={b"password": "..."}`) reaches Sentry with its value.
- **It runs synchronously inside the log call**, for every record the SDK captures (by default `INFO` and above, as breadcrumbs, whether or not an event is ever sent), **before** any SDK truncation. In tests on one developer machine, a 1 MB string full of URLs took about 1.5 to 4 seconds and 4 MB about 6 to 8 seconds; text with many credential forms next to URLs took up to about 6 seconds per MB. Do not log large or user-controlled bulk data.
- **Lazy QuerySets.** The Sentry cleaning does not run an unevaluated `QuerySet` passed directly in `extra` (in our test no query ran and no rows were sent), but the console and OpenTelemetry outputs do, and write its rows. A Django paginator `Page` in `extra` is different: the Sentry cleaning opens it and runs its query, where the plain SDK runs none. A `QuerySet` passed as a `%` argument is run and its rows can reach Sentry in the message, as with the plain SDK; in our test the cleaning ran one query more than the plain SDK.
- **Only log records are cleaned this way.** [Data you attach to Sentry yourself](#data-you-attach-to-sentry-yourself) and other data not built from a log record get the Sentry scrubbing only. If your app calls `sentry_sdk.init()` itself, none of it applies.
- **SDK debug output:** with the SDK's debug option on (for example `SENTRY_DEBUG=true`), a breadcrumb that is dropped here is printed **raw** to local stderr by the SDK. We reproduced this by forcing the cleaning to fail.
- **Hashes can reach Sentry from the `logs` level.** With `logs: SENSITIVE` and `sentry: BASIC`, log data is hashed at the stricter level. The empty-salt warning of `init_sentry()` looks only at the Sentry level, so it does not fire for this combination: with an empty `PII_HASH_SALT` the hashes are unsalted. (With the `OBSERVE_KIT` setting, startup warns about an empty salt regardless.) Set a salt.

## What your `before_send` hook may add

At every Sentry level, `NONE` included, the result of a `before_send` hook passed to `init_sentry()` may hold only these. Above `NONE`, everything is then scrubbed as usual, including redaction by credential name. This is about what is in the hook's result: what you attach before it (`set_extra` and so on) is serialized by the Sentry SDK as before, including its `repr()` of objects.

| In the hook's result | Sent as |
|---|---|
| `None`, `str`, `int`, `bool`, finite `float` | as is |
| mappings, `list`, `tuple`, `set`, `frozenset`, and their subclasses (such as `OrderedDict`, a namedtuple, a `QueryDict`) | plain objects and lists, in full; a namedtuple loses its field names, a `QueryDict` keeps one value per key |
| `datetime`, exactly this type (also as the event `timestamp`) | UTC text, such as `2026-01-02T03:04:05.000000Z` |
| `date`, `Decimal`, `UUID`, exactly these types | their standard text |
| subclasses of `str`, `int`, `float` (including `IntEnum` and `str`-based enums) | the base value; the subclass's `__str__` and `__repr__` are not used |
| `bytes`, `bytearray` and their subclasses | text decoded from the bytes |

Everything else becomes `[Filtered]`: any other object, dataclasses (also ones that subclass a type above), anything whose class defines `__sentry_repr__`, subclasses of `datetime`, `date`, `Decimal` and `UUID`, `time`, `timedelta`, paths, other enums, lazy strings, `NaN` and infinite floats, `complex`, `range`, `deque`, `array`, `memoryview` and generators. So do cycles, data nested more than 50 levels deep, containers beyond the first 100,000 and a value that raises while being copied. For a filtered object Observe Kit calls no `repr()`, `str()`, `__sentry_repr__` or repr processor. Repr processors are not run on the hook's result at all.

A dictionary key follows the same rules; when a key is filtered, so is its value. In a two-item list or tuple, if the first item is filtered, the second is too, as it may be the value of a credential name. In a list of such pairs, a filtered entry becomes a filtered pair, so the other pairs are still redacted by name. To send something else, convert it to a string or a dict yourself, and leave the secrets out.

## Data you attach to Sentry yourself

At any Sentry level above `NONE`, in what you attach with `set_extra`, `set_context`, `set_tag`, `set_user`, `add_breadcrumb`, the `capture_message` keyword arguments, span data and tags, or add in your `before_send` hook, the value under a [`BODY_SECRET_KEYS` name](#credential-redaction-otel-sentry-and-audit-sinks) becomes `[Filtered]`. These are the names `audit()` redacts:

- Names are matched exactly but case-insensitively, at any depth in dicts, lists and tuples, and in `[key, value]` pair lists under a [known databag key](#body-sanitization), top level included (`set_extra("access_token", ...)`). The whole value is replaced, whatever its type; empty strings and `None` are kept. A context or tag with a listed name is replaced too.
- In a list or tuple, wherever it sits, the item after a name from the credential list or `DROP_HEADERS` is replaced with `[Filtered]`, unless it is an empty string or `None`. A name that is the last item, or that is followed by an empty string or `None`, is kept with that item as it is. The name must be the whole item, matched exactly and case-insensitively; an item that only contains a name does not count. Ordinary lists of names are affected too: `["username", "password", "email"]` becomes `["username", "password", "[Filtered]"]`. A set has no order, so which item follows a name is not defined; send named values as a dict.
- An active `EXTRA_DROP_HEADERS`, `EXTRA_MASK_FIELDS` or (`SENSITIVE` only) `EXTRA_HASH_FIELDS` rule for the name applies instead in a dict and in a list of `[key, value]` pairs under a known key. A mask keeps part of the value. Elsewhere in a list, the item after the name becomes `[Filtered]` and no `EXTRA_*` rule is applied to it.
- A string in data you attach that contains a name from the credential list or `DROP_HEADERS` as a key (in quotes, followed by `:` or `,`) or as `name=` followed by a quote, or by `b` or `bytearray(b` and then a quote, is replaced as a whole with `[Filtered]`. The same applies to a string value in a request body (parsed or a JSON string), in `logentry.params` and in the `extra` of a log call. Messages, exception values and breadcrumb messages are not replaced by this rule. Names that you add with `EXTRA_*` settings do not trigger this rule or the list rule above. In the `=` form, one or two hyphens may start the word: `--password='x'` matches and `x-password='x'` is kept. This also removes other content of that string, such as a value that is not a secret under a listed name. A string that only is a name, or a name that is not used in one of these ways (`password policy`, `['username', 'password']`), is kept. The same applies to a stack-frame variable when you turn local variables on.
- Observe Kit's other field and text rules (email masking, URL scrubbing, `EXTRA_*`) also apply.
- Redaction works on a copy. The Sentry SDK's own `EventScrubber`, which runs earlier, can still replace top-level values **in the dict objects you passed** (we saw this for `set_user` and breadcrumb `data` with `sentry-sdk` 2.76.0), so pass a copy if you use the dict afterwards.

**Still sent as is** (tested through `init_sentry()` at `BASIC` and `SENSITIVE`):

- other names, such as `my_password` or `csrftoken`, and `code`, `key`, `session` and `sig`;
- a secret inside a string that does not name a listed credential as a key, such as `password=hunter2`, with no quote after `=` (messages and the other places the free-text rule covers have credential values redacted in the [written forms described there](#credential-redaction-otel-sentry-and-audit-sinks)) or the text the SDK makes of an object that you attach before `before_send`, when that text has no listed name (an object your hook adds is [filtered](#what-your-before_send-hook-may-add));
- the fields of a namedtuple: the SDK sends it as a list, without field names.

Event fields other than the ones listed above are not redacted by name, and attachments are sent as given. Remove secrets before you attach data. Adding an exact name to `EXTRA_DROP_HEADERS` extends removal to that name (for every sink). A log call's `extra` gets the [log rules](#log-data-in-sentry) first.

## Redis

Sentry's Redis integration puts key names in breadcrumbs (`category` `redis`), in `db.redis` spans (description, `redis.key`, `db.redis.key`, `db.query.text` and `redis.commands`) and in `cache.*` spans (description and `cache.key`). `scrub_event` replaces them with `[Filtered]` at every PII level except `NONE`: `SET 'session:abc' [Filtered]` becomes `SET [Filtered]`. When the Redis key prefix is switched on, the plain-word prefix stays (`SET session:[Filtered]`). Values of an unexpected type in these fields also become `[Filtered]`.

## Sentry metrics and logs are disabled

`init_sentry()` drops every Sentry metric (`sentry_sdk.metrics.*`) and Sentry log (`sentry_sdk.logger.*`, and the SDK's log capture) before it is sent. Neither is an event, so `before_send` never sees them and their names, bodies and attributes would reach Sentry unscrubbed. This applies at every PII level, including `NONE`, and `init_sentry()` has no option to turn them back on. Errors, transactions and breadcrumbs are unaffected; use the Prometheus metrics in Observe Kit for metrics.

It is done with `before_send_metric` and `before_send_log` because the SDK's own switches are not enough across `sentry-sdk>=2.66.1,<3`: 2.76.0 and 2.77.0 ignore `enable_metrics=False`, and send `sentry_sdk.logger` records even though `enable_logs` defaults to `False` (2.66.1 honours both).

## Body sanitization

`sanitize_body` (in `pii_rules.py`) recursively walks parsed JSON-like structures:

- `NONE` returns the body unchanged.
- `BASIC` / `SENSITIVE` drop keys in `DROP_HEADERS`, mask keys in `MASK_FIELDS`, and (at `SENSITIVE`) hash keys in `HASH_FIELDS`.
- For `MASK_FIELDS` keys whose value is not a string, the value is replaced with the literal string `"***"`.
- Lists are walked element-by-element; scalars only get sanitized when their *parent key* matches a sanitized field.
- **Lists of `[key, value]` pairs** are read as name/value data (databags) only under a known key. The keys are fixed: `form`, `headers`, `query_string`, `cookies` and `data`, matched case-insensitively (a `bytes` key too); there is no setting to add one. A pair list that is the value under one of these keys gets the same rules as a dict: pairs under dropped keys are removed, masked or hashed values are changed, credential names are redacted. Everything below such a key is read the same way, so a pair list nested deeper under `form` or `data` is also scrubbed by name. Anywhere else, including the top level of the body and keys such as `matrix`, `pairs`, `items`, `extra` or `params`, a list of `[key, value]` pairs is a positional array: its length and order are kept and nested dicts are still sanitized, but a pair whose first item is `authorization` or `password` is *not* dropped or redacted (in data attached to a Sentry event the item after a listed name is redacted, see [Data you attach to Sentry yourself](#data-you-attach-to-sentry-yourself)). Under a known key the rule can over-mask: a positional array that happens to sit under `data` is read as pairs. Sentry's own pair-list fields (`request.headers`, `query_string`, `cookies`, `data`, and `tags` on events and spans) are always read as pairs. A list that mixes pairs with other items, or whose first items are not strings, is never read as pairs.

Observe Kit itself **never logs** raw request/response bodies. See `observe_kit.conf.BODY_LOG_WARNING`.

## Extending the field sets

```python
OBSERVE_KIT = {
    "EXTRA_DROP_HEADERS": ["x-internal-token", "x-internal-key"],
    "EXTRA_MASK_FIELDS": ["ssn", "credit_card"],
    "EXTRA_HASH_FIELDS": ["customer_id"],
}
```

Values are lowercased automatically. They merge with the built-in sets; you cannot remove built-in entries via configuration.

## Configuring per sink

```python
OBSERVE_KIT = {
    "SERVICE_NAME": "my-app",
    "PII_LEVELS": {
        "logs":   "BASIC",      # keep operational debuggability
        "otel":   "BASIC",      # spans stay readable
        "sentry": "SENSITIVE",  # external service: hash user-agent and IP
        "audit":  "NONE",       # keeps raw values, including passwords and tokens
    },
    "PII_HASH_SALT": os.environ["PII_HASH_SALT"],
}
```

## Worked example

Request:

```
GET /api/users?email=alice@example.com&page=2
Headers:
  Authorization: Bearer abc123
  X-Forwarded-For: 203.0.113.5
  User-Agent: curl/8.0
```

In the request context, with `PII_LEVELS["logs"] = "BASIC"` and salt `"s3cret"`:

- `Authorization` header → dropped
- `User-Agent` header → pass through (not in `DROP_HEADERS`, hashing only applies at `SENSITIVE`)
- Query param `email=alice@example.com` → `a***@example.com`
- Query param `page=2` → unchanged

With `PII_LEVELS["sentry"] = "SENSITIVE"` and salt `"s3cret"`:

- `Authorization` header → dropped
- `User-Agent` header → `sha256("s3cret" + "curl/8.0")`
- Query param `email=alice@example.com` → `a***@example.com`
- Query param `page=2` → unchanged

The same request can land in `logs` and `sentry` at the same time with different fidelity.

## Known limitations

Scrubbing works on field names and recognisable patterns. Treat it as a safety net, not a guarantee, and keep secrets out of what you send. The following are **not** protected, checked with default settings in 0.1.0 and updated for 0.7.0.

### Tracing

- **Tokens in path segments**, such as `/reset/<token>/`, are exported as is. They are not only on spans: they also appear in the `request_complete` and `django.request` logs and, in Sentry, in `request.url`, the `http.path` tag and, for a URL that matches no route, the transaction name (for a matched route the transaction name is the route pattern).
- **Free text** has the value of a listed name redacted only in the [written forms described there](#credential-redaction-otel-sentry-and-audit-sinks). `code=`, `key=`, `session=` and `sig=`, and names after another character (`config.password=`) are kept. An unquoted `name=value` value that contains a space, `&`, a quote, `<` or `>` is only redacted up to it. Other free-text secrets and personal data (names, phone numbers, bare tokens) and unlisted names such as `my_password` are not redacted.
- **Source lines in stack traces.** `exception.stacktrace` includes lines of source code, so a secret written there as a literal is exported unless it matches a pattern that is redacted.
- **Your own telemetry** is not sanitized: spans, attributes and events your code creates, including those you add to the current request span. When an exception leaves one of your own child spans, the OpenTelemetry SDK records it there **unsanitized** by default. Observe Kit does not sanitize spans from other instrumentation either, except the query spans from [`init_postgres()`](postgres.md#what-is-hidden), which always have SQL literals replaced by `?`, no query parameters and no exception message, whatever `PII_LEVELS["otel"]` is.
- **Over-masking:** `logo@2x.png` is masked like an email, and a percent-encoded value that also has an `@` (such as the path `/@user/a%20b`) can become `[Filtered]`.
- **Span names and routes:** a request span is named after the **raw path** (`GET /users/42/`), even when `http.route` holds the route pattern. Only DRF ViewSets with `DRFIntegrationMiddleware` are renamed (`drf.<ViewSet>.<action>`), and requests with no matched route are renamed to just the method (`GET`) while `CLASSIFY_UNRESOLVED_ROUTES` is on (default); with it off, `http.route` is the raw path too. Raw paths have high cardinality.
- **`NONE`** leaves spans unsanitized.

### Sentry

- **Source code lines** around each stack frame are sent, so a secret written as a literal in source can reach Sentry.
- **Stack-frame local variables** are not sent by default (`init_sentry(include_local_variables=False)`; the `OBSERVE_KIT["SENTRY_DSN"]` auto-initialisation has no setting to turn them on). To send them, call `init_sentry(..., include_local_variables=True)` yourself, and leave the DSN out of `OBSERVE_KIT` and the `SENTRY_DSN` environment variable. The usual scrubbing then applies but **misses a lot**: for example names, a phone number in a variable not named `phone`, `my_password`, and a secret inside a string that names no listed credential as a key are sent as is. `password` / `token` keys in a dict local are redacted by [credential name](#data-you-attach-to-sentry-yourself).
- **Log data** is cleaned with the log record rules and has their gaps, plus those listed under [log data in Sentry](#log-data-in-sentry): `str()` and `repr()`, top-level `bytes` keys, data not built from a log record, your own `sentry_sdk.init()`, and SDK debug output.
- **Credential names in data you attach** are redacted by [exact listed name only](#data-you-attach-to-sentry-yourself): other names and namedtuple fields are sent as is, and a secret inside a string that names no listed credential as a key can be too.
- **`csrftoken` and `sessionid`** are not on the credential list, so a cookie value nested inside data you attach or log is not redacted. `csrfmiddlewaretoken` is on the list, so it is redacted wherever the list applies; the other limits on this page apply to it as to `password`, such as a form-encoded string you attach.
- **Cron check-ins** (`sentry_sdk.monitor`, `capture_checkin`) are still sent. They pass through your `before_send` hook (returning `None` drops them) and then the event scrubbing, which has the gaps listed here.
- **Your own `sentry_sdk.init()` call** made after `init_sentry()`, with or without `data_collection`, replaces its client: neither Observe Kit's scrubbing nor the metrics and logs drop applies, and the SDK's defaults apply, which send local variables.

- **Attachments** (for example `scope.add_attachment(...)`) are sent as given.
- **Bare credentials in free text** have the [gaps listed under tracing](#tracing).
- **Phone numbers in free text** are not redacted, including `phone=0812345678` written in prose. Email addresses in free text are masked.
- **Credential names not on the list.** Names are matched exactly against the [list above](#credential-redaction-otel-sentry-and-audit-sinks), so `my_password`, `csrftoken`, and bracketed names such as `token[]` or `user[password]` keep their values in URLs, query strings and request bodies. (A nested body such as `{"user": {"password": "..."}}` is redacted.) Adding the exact name to `EXTRA_DROP_HEADERS` removes it from URL queries and parsed request bodies; it does not help in free text.
- **`;`-separated query pairs** (`?a=1;token=...`) are not split by the URL scrubbing, so a later `code=`, `key=`, `session=` or `sig=` is not redacted. The [free-text rule](#credential-redaction-otel-sentry-and-audit-sinks) usually catches the other listed names where it applies.
- **A URL query with raw delimiters** can be redacted only partly. A value such as `x#y` in `?a=1&token=x#y`, or in some positions one with `;`, `,`, `|`, `)`, `]` or `}`, can be redacted only up to that character. After such a character earlier in the query, or when the value is a raw URL, a later `&token=...` can be left as it is. Percent-encode query values.

### Log records

Log sanitization is the narrowest safety net here. **Do not log secrets, personal data, `request.META`, or large objects.**

**Not cleaned**

- **Free text**, apart from emails, URLs and [credential values in the written forms described there](#credential-redaction-otel-sentry-and-audit-sinks) (which has the [gaps listed under tracing](#tracing)): `my_password=...` in a sentence, bare tokens, phone numbers and names. This covers positional arguments (`logger.info("password %s", value)`), the `str()` of any object and the arguments of an exception object.
- **Names that are not listed:** `my_password`, `csrftoken`, `sessionid` or `user[password]` keep their values, also when nested, as do `code`, `key`, `session` and `sig` outside URL queries and `QUERY_STRING`. Names and addresses under any other key are not recognised.
- **Mixed collections:** a list or set that mixes `[key, value]` pairs with other items is not read as pairs. In data attached to a Sentry event, the item after a listed name is redacted in any list or tuple (see [Data you attach to Sentry yourself](#data-you-attach-to-sentry-yourself)).
- **Pair lists under other keys:** a list of `[key, value]` pairs is [read as name/value data only under `form`, `headers`, `query_string`, `cookies` or `data`](#body-sanitization). Under any other key (`extra["pairs"]`, a log `extra` field, an `audit()` payload) it is positional, so `[["password", "hunter2"]]` is kept as it is. Send such data as a dict, or under one of those keys. In data attached to a Sentry event the item after a listed name is redacted there too.
- **A cookie dict** under another name, or passed as the message or an argument (`request.COOKIES`), keeps `sessionid`.
- **The request reduction is narrow.** It applies only to an `HttpRequest` (or DRF `Request`) under the top-level `request` extra key or passed directly as a log argument. It does not apply to (a) another value under `request` (a string, mock or custom object): raw at `NONE`, and at `BASIC`/`SENSITIVE` only secret-keyed values are redacted; (b) a request nested inside another extra value; (c) a request already formatted into the message (`LOGGER.error(f"hit {request}")`), whose query shows in the message and in Sentry's `logentry` and breadcrumb message at every level. A request passed as a log argument (`LOGGER.error("hit %s", request)`, or as a value of a single mapping argument) is reduced to `<METHOD path>` before the message is formatted, at every level, but not one nested inside another argument. Log `extra={"request": request}`, or the method and path explicitly.
- **The rest of `request.META`.** Only header, cookie and `QUERY_STRING` entries are treated. Under `runserver`, `META` includes the process environment, so its secrets are written unless their names are listed.
- **Dataclasses with a hand-written `__repr__`:** hiding a field there does not hide it from the logs.
- **The headers and query params kept in the request context** get the built-in and `EXTRA_*` field rules but no credential redaction.

**Outputs not covered**

- Handlers and formatters Observe Kit does not configure: your own (including those you pass through `configure_logging(extra=...)` without `RequestFormatter`), Django's `django` and `django.server` handlers, and `logging.lastResort`. Sentry has [its own handling](#log-data-in-sentry).
- If writing to the stream fails, Python's `logging` error handler prints the original, unsanitized message and arguments.
- A custom `RequestFormatter` format string that uses `%(exc_info)s` or other core record fields has not been tested. An attribute named like a core `LogRecord` field is treated as one.

**Side effects, size and cost**

- **Every sequence is opened.** A Django paginator `Page` is a sequence: logging one runs its query. In `extra`, every row of that page is then written. `memoryview` and `array.array` values are written as lists of numbers, so text inside them is not scrubbed.
- **Large data is cut off.** At most 20,000 entries and items are copied per record and output, and nesting stops at 50 levels. What is cut off becomes `[Filtered]`: a list is replaced whole, and containers processed after the budget is spent become `[Filtered]` too. If a `%` format string no longer fits a cut-off argument (for example a large dict used with `%(name)s`), the whole record becomes the failure placeholder and loses its request fields, including `trace_id`.
- **There is no limit on total text size.** The 20,000 budget counts items, not characters. In a test on one developer machine, a single record with 1,000 crafted 10 KB strings took about 20 seconds of CPU on one output, and about 50 seconds when the strings held many credential forms next to URLs. Do not log unbounded or user-controlled bulk data.
- **Every record costs more CPU:** in microbenchmarks, roughly 25 to 40 times the console CPU time of the unsanitized formatter for a small record (a 200-character message and a few `extra` fields: about 0.3 to 0.4 ms against 0.01 ms), linear in record size and paid again for each output.
- **An invalid setting blanks the logs.** If reading `OBSERVE_KIT` settings fails at runtime, even on an unrelated key such as `METRICS_AUTH`, every record becomes the failure placeholder until it is fixed.

### `audit` sink

`audit()` [redacts only the listed names](#credential-redaction-otel-sentry-and-audit-sinks). With default settings these are **still stored as given**:

- credentials under other names, such as `my_password`, `csrftoken`, `sessionid`, `user[password]` or `x_password`;
- values under `code`, `key`, `session` and `sig`;
- credentials inside a string value: free text, URLs with `?token=...` or `user:password@` (also in header values such as `Referer`), or serialized JSON;
- `action`, `object_id`, and the `user_agent` column;
- `[key, value]` pairs in a list that mixes them with other items, or in a `set` or `frozenset` of pairs;
- `request.META` passed as data: `HTTP_AUTHORIZATION`, `HTTP_COOKIE` and `QUERY_STRING` get no special handling.

For a `QueryDict` such as `extra=request.POST`, one value is stored per key (the last one) at any level above `NONE`.

**Values the database rejects.** `user_agent` and `remote_addr` are cut to their column length, after the mask and hash rules. In those two columns and in `extra`, `before` and `after`, NUL and lone surrogate characters are stored as U+FFFD, and `NaN` and infinite floats in the JSON data as the strings `"nan"`, `"inf"` and `"-inf"`. Other values are **not** altered: on PostgreSQL, **`audit()` raises and writes no row** if the `action` or tenant ID is longer than 128 characters, the `object_id` (from `obj.pk`) is longer than 256, the object type (the class name of `obj`) is longer than 128, or the `action`, tenant ID or object ID contains a NUL or lone surrogate. Cutting an identity could attribute a row to another tenant or object. A tenant ID from the trusted header or the host is already limited to 128 safe characters; `request.tenant.id`, `action` and `obj.pk` are your application's values, so check them. SQLite does not enforce column lengths.

Ordinary ORM calls refuse to change or delete audit rows (see below), so do not count on cleaning up such a secret later. Remove secrets before calling `audit()`, or add the exact name of a payload field to `EXTRA_DROP_HEADERS`.

**Immutability is a guard against ordinary ORM calls, not a guarantee.** `save()` and `delete()` on a loaded row, and `update()`, `bulk_update()` and `delete()` through `AuditLog.objects`, raise `AuditLogImmutableError`, and the admin does not allow adds, changes or deletes. Rows can still be changed or removed, for example by `update()` and `delete()` on `AuditLog._base_manager`, by `bulk_create(..., update_conflicts=True)`, by deleting the actor's user (`on_delete=SET_NULL` clears `actor`), and by direct SQL. If you need more, also restrict `UPDATE` and `DELETE` on the table in the database (note that `SET_NULL` is itself an `UPDATE`).

### Wagtail extra on older Python

As of 2026-11-28, installing `django-observe-kit[wagtail]` resolves releases with published security advisories on some interpreters, because the patched releases do not support them: Python 3.10 gets a vulnerable `pillow` and `soupsieve`, and Python 3.11 before 3.11.5 gets a vulnerable `soupsieve`. Use **Python 3.11.5 or later** with the `wagtail` extra.

## Related

- [`docs/configuration.md`](configuration.md) — all `OBSERVE_KIT` keys, including `PII_LEVEL`, `PII_LEVELS`, `PII_HASH_SALT`, and the `EXTRA_*` overrides
- [`docs/middleware.md`](middleware.md) — where sanitization runs in the request lifecycle
- `src/observe_kit/pii_rules.py`, `src/observe_kit/conf.py` — implementation
