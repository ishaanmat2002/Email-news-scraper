"""Shared Gemini call with model fallback, used by email_scout.py and web_scraper.py."""
from google import genai
from google.genai import types
from google.genai.errors import ClientError, ServerError
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

FALLBACK_MODELS = ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite")
REQUEST_TIMEOUT_MS = 180_000  # one hung request must not eat the whole job timeout

# Models that reject thinking_budget=0 with 400 INVALID_ARGUMENT.
# Filled in at runtime as well, so a newly added model self-corrects.
_NO_THINKING_BUDGET = {"gemini-3.5-flash-lite"}


def is_retryable(exception):
    """5xx errors and 429 rate limits are worth retrying; other 4xx are not."""
    if isinstance(exception, ServerError):
        return True
    return isinstance(exception, ClientError) and exception.code == 429


def _log_retry(retry_state):
    error = retry_state.outcome.exception()
    print(f"⏳ Gemini attempt {retry_state.attempt_number} failed ({getattr(error, 'code', '?')}); "
          f"retrying in {retry_state.next_action.sleep:.0f}s...", flush=True)


def _config(model, max_output_tokens, tools=None):
    kwargs = dict(
        max_output_tokens=max_output_tokens,
        temperature=0.2,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    if tools:
        kwargs["tools"] = tools
    if model not in _NO_THINKING_BUDGET:
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
    return types.GenerateContentConfig(**kwargs)


@retry(
    retry=retry_if_exception(is_retryable),
    wait=wait_exponential(multiplier=5, min=10, max=60),
    stop=stop_after_attempt(4),  # ~1 min per model before falling back
    before_sleep=_log_retry,
    reraise=True,
)
def _generate_once(client, model, prompt, max_output_tokens, tools=None):
    try:
        return client.models.generate_content(
            model=model, contents=prompt, config=_config(model, max_output_tokens, tools)
        )
    except ClientError as error:
        if error.code == 400 and model not in _NO_THINKING_BUDGET:
            # Some models refuse thinking_budget=0; retry once without it.
            print(f"⚠️ {model} rejected the thinking config; retrying without it.", flush=True)
            _NO_THINKING_BUDGET.add(model)
            return client.models.generate_content(
                model=model, contents=prompt, config=_config(model, max_output_tokens, tools)
            )
        raise


def generate_report(api_key, prompt, max_output_tokens=32768, tools=None,
                    attempts_per_model=4, fallback_on_rate_limit=True):
    """Run the prompt down the fallback chain and return the finished text."""
    client = genai.Client(
        api_key=api_key, http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS)
    )
    response = None
    for index, model in enumerate(FALLBACK_MODELS):
        try:
            print(f"🧠 Calling {model}...", flush=True)
            call = _generate_once.retry_with(stop=stop_after_attempt(attempts_per_model))
            response = call(client, model, prompt, max_output_tokens, tools)
            break
        except Exception as error:
            last = index == len(FALLBACK_MODELS) - 1
            if (not fallback_on_rate_limit and isinstance(error, ClientError)
                    and error.code == 429):
                raise
            # Timeouts/connection errors are not ClientError/ServerError; treat them as retryable too.
            fallback_worthy = is_retryable(error) or not isinstance(error, ClientError)
            if last or not fallback_worthy:
                raise
            print(f"⚠️ {model} unavailable ({error.__class__.__name__}); "
                  f"trying {FALLBACK_MODELS[index + 1]}.", flush=True)

    if not response.candidates:
        raise RuntimeError("Gemini returned no candidates.")
    candidate = response.candidates[0]
    finish_reason = getattr(candidate.finish_reason, "name", str(candidate.finish_reason))
    if finish_reason not in ("STOP", "FinishReason.STOP"):
        raise RuntimeError(f"Gemini generation did not finish cleanly: {finish_reason}")
    text = response.text
    if not text or not text.strip():
        raise RuntimeError("Gemini returned an empty report.")
    return text
