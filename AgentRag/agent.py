"""The model, the OpenRouter client, and the errors the agent raises.

The question-answering flow itself is in pipeline.py (steps 1-6); georag_agent.py is what the UI
calls. This module is kept small on purpose: MODEL lives here so changing it is one reviewed line.
"""
import os
from typing import Optional


# --- Errors: the UI catches AgentError and shows str(e) -------------------------------------

class AgentError(RuntimeError):
    """Base class for every error the agent raises on purpose. The message is meant for people."""


class InvalidRequestError(AgentError):
    """The question or location passed in doesn't match the contract."""


class LLMNotConfiguredError(AgentError):
    """No OpenRouter key was given, or OpenRouter rejected it."""


class LLMRateLimitError(AgentError):
    """OpenRouter's rate limit was hit (common on free models) - retry shortly."""


class LLMError(AgentError):
    """OpenRouter failed, or the LLM answered in a shape the agent can't use - retry."""


# --- LLM setup -------------------------------------------------------------------------------

# The model for every LLM call. Hardcoded on purpose: never read it from .env or the caller.
# Claude Haiku 5.5 (DECISIONS_LOG P2-81): OpenRouter dropped Gemini 2.5 Flash (P2-68) in December 2026.
# On the 37 test questions Haiku kept follow-ups and dates; about 0.12 cents a question, 4-5 s an answer.
# If a call fails (a key with no credit, the model dropped, an outage), the same call goes to the free
# router. Changing it is a deliberate code change reviewed through a PR, not a local setting.
MODEL = "anthropic/claude-haiku-5.5"
FALLBACK_MODELS = ["openrouter/free"]
# "Dig deeper" (DECISIONS_LOG P2-82) writes its one answer with a stronger model: only when the user asks for it.
DEEP_MODEL = "anthropic/claude-sonnet-5.5"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
# Without a timeout a dropped connection waits forever; an answer takes 2-11 s, so a call that hasn't
# answered in 60 s is given up and tried once more.
REQUEST_TIMEOUT_S = 60
MAX_RETRIES = 1


def _client(api_key: str, model: str):
    from langchain_openai import ChatOpenAI
    return ChatOpenAI(model=model, api_key=api_key, base_url=OPENROUTER_BASE_URL, temperature=0,
                      timeout=REQUEST_TIMEOUT_S, max_retries=MAX_RETRIES,
                      extra_body={"usage": {"include": True}})   # OpenRouter reports the cost of each call


def get_llm(api_key: Optional[str] = None, model: Optional[str] = None, deep: bool = False):
    """An OpenRouter chat client on the caller's key.

    Everyone who runs the agent (including the UI team) uses their OWN OpenRouter key: passed
    as api_key, or else OPENROUTER_API_KEY from AgentRag/.env (copy .env.example). The key is
    never hardcoded, never logged, and never sent anywhere except OpenRouter.

    model: only the evaluation harness passes this, to compare models. The app always uses MODEL,
    with FALLBACK_MODELS behind it; a model chosen for comparison gets no fallback.
    deep: the client for a "dig deeper" answer: DEEP_MODEL, then MODEL and FALLBACK_MODELS behind it.

    The fallback is done here, call by call, and not with OpenRouter's "models" list: every call the agent
    makes forces a tool (the structured answer), and with a "models" list OpenRouter then skips the Claude
    models and answers from the next one, the free router (P2-81).
    """
    api_key = api_key or os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        raise LLMNotConfiguredError(
            "No OpenRouter API key. Pass api_key=... to query(), or copy AgentRag/.env.example "
            "to AgentRag/.env and put your own key in it (https://openrouter.ai/keys).")
    default = DEEP_MODEL if deep else MODEL
    if model is not None and model != default:
        return _client(api_key, model)
    import openai
    chain = [DEEP_MODEL, MODEL, *FALLBACK_MODELS] if deep else [MODEL, *FALLBACK_MODELS]
    first, *rest = [_client(api_key, m) for m in chain]
    # any API error (no credit, model gone, outage, timeout) tries the next model; a rejected key fails on
    # every model alike and is reported by llm_calls.structured_call
    return first.with_fallbacks(rest, exceptions_to_handle=(openai.APIError,))
