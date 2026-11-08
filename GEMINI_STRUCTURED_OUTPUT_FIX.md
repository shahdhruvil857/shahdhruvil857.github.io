# Gemini 3.6 Flash structured-response fix

- Hard-set model: `gemini-3.6-flash`.
- Uses the official Google Gen AI Python SDK: `client.models.generate_content(...)`.
- Uses `response_mime_type=application/json` and a Pydantic `response_schema`.
- Reads `response.parsed` first; only falls back to `response.text` if the SDK does not provide a parsed object.
- Uses strict enums/ranges for decision, confidence and option type to prevent malformed trade decisions.
- Never attempts to repair truncated JSON. Invalid/empty output fails closed to `WAIT` with diagnostic details.
- The old `GEMINI_RESPONSE_INVALID` status is removed; the safe status is `GEMINI_STRUCTURED_OUTPUT_WAIT`.
- Daily free-tier 429 quota exhaustion is not retried.
- Temporary 429/5xx responses use bounded backoff.
- `.env.example` no longer enables an always-call loop and does not advertise a daily quota above the free-tier limit.

Google documents structured output with `response_mime_type` + `response_schema` and notes that the SDK can expose the parsed result through `response.parsed`.
