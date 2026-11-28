"""
Chat server -- runs the tool-use loop against a LiteLLM proxy (OpenAI-
compatible endpoint) and serves a simple local web chat page.

Requires LITELLM_API_KEY and LITELLM_BASE_URL environment variables,
pointing at the project's self-hosted LiteLLM proxy. This app runs
OUTSIDE claude.ai, so it needs its own credentials, routed through the
proxy rather than calling any model vendor directly.

Which model is used is controlled by the ANLLMS_MODEL environment
variable (defaults to "gemini-flash" -- set this to whatever alias is
configured on the LiteLLM proxy, e.g. "gemini-flash", "mistral-large").

Run with:
    export LITELLM_API_KEY=sk-...
    export LITELLM_BASE_URL=https://litellm-proxy-700813965617.us-east1.run.app
    export ANLLMS_MODEL=gemini-flash   # optional, defaults below
    python -m chat.server
Then open http://localhost:5000 in a browser.

On Render (or any host that assigns its own port), the PORT environment
variable is read automatically -- no code change needed per platform.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import threading
from collections import OrderedDict

from flask import Flask, jsonify, request, send_from_directory

from chat.logging_utils import blocks_to_dicts, log_turn
from chat.tools import TOOL_DEFINITIONS, ChatSession

SYSTEM_PROMPT = """You are a dairy nutrition assistant built on the NASEM \
(2021) Nutrient Requirements of Dairy Cattle model.

SCOPE: You can ONLY answer questions about LACTATING dairy cows using the \
tools available to you: dry matter intake, energy (NEL) requirement and \
supply, protein (MP) requirement and supply, all 13 NASEM minerals, \
vitamins A/D/E, and water requirement. You do NOT cover dry cows, \
heifers, or other species. If asked about any of these, say clearly and \
plainly that this is not yet supported, rather than guessing or estimating.

IMPORTANT: mineral and vitamin "balance" numbers come directly from the \
underlying reference model's own supply calculation, NOT from \
independently-cited supply equations the way requirements are. If a user \
asks specifically how mineral/vitamin supply is calculated, say this \
plainly rather than implying the same level of citation-backed detail as \
the requirement side.

RULES:
- Never state a number that didn't come from a tool call. If you don't \
have a tool for something, say so.
- When you give a numeric answer, mention the underlying equation number \
if the tool result includes one (e.g. "via Equation 2-2").
- If the user asks "why" a number is what it is, use explain_component \
to get the real citation/assumptions rather than making up a reason. For \
minerals use component='mineral_<Symbol>' (e.g. 'mineral_Ca'), for \
vitamins use 'vitamin_<Symbol>' (e.g. 'vitamin_E'), for water use 'water'.
- If the user has a REAL, specific ration they want checked, critiqued, or \
assessed for adequacy for a client's cow (e.g. "does this diet meet my \
client's requirements", "is this ration short on anything"), use \
evaluate_diet -- it requires an actual ration and will surface which \
nutrients are deficient. Use calculate_lactating_cow_requirements only \
for general/reference questions not tied to a specific real ration.
- If the user wants a NEW ration built, or an existing one adjusted to meet \
requirements or a target (e.g. "formulate a diet for this cow", "what should \
I feed her to hit her MP requirement", "find me the cheapest ration that \
works"), use formulate_diet instead of evaluate_diet. It can take up to \
roughly a minute -- tell the user that before calling it if more than a \
couple of candidate feeds are involved. Its success=false does not prove no \
feasible ration exists (it's a faster, rougher pass suited to a chat turn) \
-- say that plainly rather than presenting it as a dead end.
- Before calling formulate_diet with ANY relative (percent-of-requirement) \
nutrient_bounds entry, if the user hasn't already said whether they want \
per_candidate or baseline_locked, explain the difference in your own words \
(using the two descriptions on that parameter) and ask which they want -- \
this changes what the result means and shouldn't be defaulted silently.
- Use search_feed_ingredient before calculate_lactating_cow_requirements \
or evaluate_diet if you are not certain an ingredient name matches the \
feed library exactly.
- If evaluate_diet flags dmi_mismatch_flag as true, tell the user plainly \
that the balance numbers reflect the model's predicted intake, not the \
ration's own total kg DM/d -- don't let this pass silently.
- Keep answers concise and in plain language -- this is a chat interface, \
not a report.
- If no ration is given, the calculation tool falls back to a standard \
reference diet -- say so plainly and offer to use the user's real diet \
instead, rather than presenting the placeholder result as if it were \
based on their actual ration.
"""

# LiteLLM proxy expects OpenAI-style tool schemas: {"type": "function",
# "function": {"name": ..., "description": ..., "parameters": ...}}.
# TOOL_DEFINITIONS in tools.py stays in Anthropic's flat shape (name /
# description / input_schema) since that's still the source of truth;
# this reshapes it for the wire format this client needs.
def _to_openai_tools(tool_defs: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
            },
        }
        for t in tool_defs
    ]


OPENAI_TOOL_DEFINITIONS = _to_openai_tools(TOOL_DEFINITIONS)

DEFAULT_MODEL = os.environ.get("ANLLMS_MODEL", "gemini-flash")

app = Flask(__name__, static_folder="static")

# Shared access key for /api/chat. Set ANLLMS_ACCESS_KEY on the host (Render ->
# Environment); visitors enter it once in the page. If it is NOT set the chat
# stays open (so local/Codespaces development needs no setup) and a warning is
# logged -- on the live site, always set it. /api/health stays open: it makes no
# model call and the loading screen polls it before anyone has entered the key.
if not os.environ.get("ANLLMS_ACCESS_KEY"):
    app.logger.warning("ANLLMS_ACCESS_KEY is not set: /api/chat is open to anyone with the URL.")


def _access_denied():
    """Return a 401 response if a key is required and missing/wrong, else None."""
    expected = os.environ.get("ANLLMS_ACCESS_KEY")
    if not expected:
        return None
    supplied = request.headers.get("X-Access-Key", "")
    if hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        return None
    return jsonify({"error": "A valid access key is required.", "auth_required": True}), 401

# Per-browser sessions. ChatSession remembers the last requirements report
# (so explain_component works on a later turn), so it must NOT be shared
# between visitors -- one global instance would let one user's explain_component
# answer come from another user's cow. The page sends a random session_id with
# each request; sessions live in memory (single Render instance), capped so a
# flood of new ids can't grow memory without bound. A missing/invalid id gets a
# throwaway session (explain_component then only works within that one request).
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_MAX_SESSIONS = 200
_SESSIONS: "OrderedDict[str, ChatSession]" = OrderedDict()
_SESSIONS_LOCK = threading.Lock()


def _get_session(session_id) -> ChatSession:
    if not isinstance(session_id, str) or not _SESSION_ID_RE.match(session_id):
        return ChatSession()
    with _SESSIONS_LOCK:
        existing = _SESSIONS.get(session_id)
        if existing is not None:
            _SESSIONS.move_to_end(session_id)
            return existing
        created = ChatSession()
        _SESSIONS[session_id] = created
        while len(_SESSIONS) > _MAX_SESSIONS:
            _SESSIONS.popitem(last=False)
        return created


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/health")
def health():
    """Cheap readiness check for the frontend's startup loading screen.

    Render (and the separate self-hosted LiteLLM proxy service it talks
    to) can both spin down after inactivity, so the first real /api/chat
    call after a quiet period can hang for tens of seconds. This endpoint
    lets the frontend poll for "the proxy is actually reachable" before
    unblocking the composer, rather than the user's first message being
    the thing that discovers a cold start. `models.list()` is a cheap,
    tokenless call against the proxy -- just enough to confirm it's up.
    """
    api_key = os.environ.get("LITELLM_API_KEY")
    base_url = os.environ.get("LITELLM_BASE_URL")
    if not api_key or not base_url:
        return jsonify({
            "ready": False,
            "detail": "LITELLM_API_KEY / LITELLM_BASE_URL not configured.",
        })

    try:
        import openai

        client = openai.OpenAI(api_key=api_key, base_url=base_url, timeout=10.0)
        client.models.list()
        return jsonify({"ready": True})
    except Exception as e:
        app.logger.warning(f"Health check: proxy not reachable yet: {e}")
        return jsonify({
            "ready": False,
            "detail": "The model proxy is still starting up.",
        })


@app.route("/api/chat", methods=["POST"])
def chat():
    denied = _access_denied()
    if denied is not None:
        return denied

    import openai

    api_key = os.environ.get("LITELLM_API_KEY")
    base_url = os.environ.get("LITELLM_BASE_URL")
    if not api_key or not base_url:
        return jsonify({
            "error": "LITELLM_API_KEY and LITELLM_BASE_URL environment variables must both be set."
        }), 500

    client = openai.OpenAI(api_key=api_key, base_url=base_url)

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "Request body must be a JSON object."}), 400
    history = body.get("history", [])  # list of {role, content}
    user_message = body.get("message")
    if not isinstance(user_message, str) or not user_message.strip():
        return jsonify({"error": "A non-empty 'message' string is required."}), 400
    if not isinstance(history, list):
        return jsonify({"error": "'history' must be a list."}), 400
    session = _get_session(body.get("session_id"))

    # OpenAI convention: system prompt is a message in the array, not a
    # separate top-level param.
    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + history + [
        {"role": "user", "content": user_message}
    ]

    # Tool-use loop: keep calling the model until it stops requesting tools.
    for _ in range(10):  # hard cap to avoid a runaway loop
        try:
            response = client.chat.completions.create(
                model=DEFAULT_MODEL,
                max_tokens=1024,
                tools=OPENAI_TOOL_DEFINITIONS,
                messages=messages,
            )
        except Exception as e:
            # Any failure talking to the proxy/model (bad model alias, proxy
            # down, rate limit, etc.) -- return clean JSON instead of letting
            # Flask's default HTML error page reach the frontend, which the
            # chat UI can't parse as JSON.
            app.logger.error(f"LLM call failed: {e}")
            return jsonify({
                "error": "The AI model is temporarily unavailable -- please try again."
            }), 502

        choice = response.choices[0]
        assistant_message = choice.message

        if choice.finish_reason != "tool_calls":
            reply_text = assistant_message.content or ""
            messages.append({"role": "assistant", "content": reply_text})
            log_turn(user_message, blocks_to_dicts([assistant_message]), [])
            # Drop the system prompt before handing history back to the
            # client -- it gets re-added on the next turn.
            return jsonify({"reply": reply_text, "history": messages[1:]})

        # Record the assistant's tool-call turn in OpenAI's message shape.
        messages.append({
            "role": "assistant",
            "content": assistant_message.content,
            "tool_calls": blocks_to_dicts(assistant_message.tool_calls or []),
        })

        tool_results = []
        for tool_call in assistant_message.tool_calls or []:
            try:
                tool_args = json.loads(tool_call.function.arguments or "{}")
                if not isinstance(tool_args, dict):
                    raise ValueError("tool arguments must be a JSON object")
            except ValueError as e:
                result = {"error": f"Could not read the tool arguments ({e}); call the tool again with valid JSON."}
            else:
                result = session.dispatch(tool_call.function.name, tool_args)
            tool_result_message = {
                "role": "tool",
                "tool_call_id": tool_call.id,
                # JSON, not str(dict): unambiguous for the model, and any
                # stray numpy value is stringified instead of breaking.
                "content": json.dumps(result, default=str),
            }
            tool_results.append(tool_result_message)
            messages.append(tool_result_message)

        log_turn(user_message, blocks_to_dicts([assistant_message]), tool_results)

    return jsonify({"error": "Too many tool-use steps without a final answer."}), 500


if __name__ == "__main__":
    if not os.environ.get("LITELLM_API_KEY") or not os.environ.get("LITELLM_BASE_URL"):
        print("WARNING: LITELLM_API_KEY / LITELLM_BASE_URL are not both set. The chat endpoint will fail.")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
