"""Live generation on Hugging Face ZeroGPU, with a stub when no GPU is available.

ZeroGPU wants the model loaded at module level (moved to "cuda" outside any GPU function) and the generate
function decorated with `@spaces.GPU`. Without `spaces`, `torch` or `transformers` (a laptop, the tests),
`AVAILABLE` is False and `generate` returns None: the app then shows the assembled prompt as a preview and
says that live mode needs the Space's GPU.

The model id comes from the env var MORS_MODEL (default below). Candidates and their licences: NOTES.md.

Provider shaping (`shape`) is outside MORS (Preset §2: adapters shape the canonical list for an API). The
chat templates of the candidate models allow one leading system message and strictly alternating
user/assistant turns, so later system messages are folded into the neighbouring user turn and consecutive
turns of one role are merged. The trace keeps the canonical list; the app shows the shaped one next to it.
"""
import os

DEFAULT_MODEL = "mistralai/Mistral-Nemo-Instruct-2407"
MODEL_ID = os.environ.get("MORS_MODEL", DEFAULT_MODEL)
MAX_NEW_TOKENS = int(os.environ.get("MORS_MAX_NEW_TOKENS", "450"))
GPU_SECONDS = int(os.environ.get("MORS_GPU_SECONDS", "60"))

AVAILABLE = False
REASON = ""
tokenizer = None
model = None

try:
    if os.environ.get("MORS_NO_MODEL"):
        raise ImportError("MORS_NO_MODEL is set")
    import spaces  # noqa: F401  (Hugging Face ZeroGPU)
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    # Mistral tokenizers on the Hub carry a pre-tokenizer regex that transformers corrects only on request
    _tok_kwargs = {"fix_mistral_regex": True} if "mistral" in MODEL_ID.lower() else {}
    tokenizer = AutoTokenizer.from_pretrained(MODEL_ID, **_tok_kwargs)
    model = AutoModelForCausalLM.from_pretrained(MODEL_ID, dtype=torch.bfloat16)  # transformers >= 4.56
    model.to("cuda")
    model.eval()
    AVAILABLE = True
except Exception as e:  # no GPU stack here: live mode falls back to a preview
    REASON = "%s: %s" % (type(e).__name__, str(e)[:200])

STUB_MESSAGE = ("Live mode needs the Space's GPU. This copy of the playground runs without one, so here is "
                "the prompt the engine assembled for your message: the trace shows it, with no reply.")


def shape(messages):
    """Canonical MORS messages -> (chat-template messages, prefill text or None). Outside MORS (Preset §2)."""
    msgs = [dict(role=m["role"], content=m["content"]) for m in messages]
    prefill = None
    # the trailing assistant messages are the prefill (Preset 8.1); sent as one message, they are joined with a blank
    # line (revision 17): on a continue with a prefill block, the block's text, a blank line, then the partial text
    k = len(msgs)
    while k > 1 and msgs[k - 1]["role"] == "assistant":
        k -= 1
    if k < len(msgs) and msgs[k - 1]["role"] != "assistant":
        prefill = "\n\n".join(m["content"] for m in msgs[k:])
        msgs = msgs[:k]
    system_parts = []
    i = 0
    while i < len(msgs) and msgs[i]["role"] == "system":
        system_parts.append(msgs[i]["content"])
        i += 1
    rest = []
    for m in msgs[i:]:
        if m["role"] == "system":
            # a later system message becomes a bracketed note in a user turn
            rest.append({"role": "user", "content": "[" + m["content"] + "]"})
        else:
            rest.append(m)
    merged = []
    for m in rest:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1]["content"] += "\n\n" + m["content"]
        else:
            merged.append(dict(m))
    if merged and merged[0]["role"] == "assistant":
        merged.insert(0, {"role": "user", "content": "[The scene begins.]"})
    if merged and merged[-1]["role"] == "assistant" and prefill is None:
        merged.append({"role": "user", "content": "[Continue.]"})
    out = []
    if system_parts:
        out.append({"role": "system", "content": "\n\n".join(system_parts)})
    out += merged
    if prefill is not None:
        out.append({"role": "assistant", "content": prefill})
    return out, prefill


def sampling_kwargs(hints):
    """Preset `sampling` hints (§12) mapped to transformers' generate arguments."""
    kw = {"do_sample": True, "temperature": 0.8, "top_p": 0.95}
    if hints:
        if hints.get("temperature") is not None:
            kw["temperature"] = float(hints["temperature"])
        if hints.get("top_p") is not None:
            kw["top_p"] = float(hints["top_p"])
        if hints.get("top_k") is not None:
            kw["top_k"] = int(hints["top_k"])
        if hints.get("min_p") is not None:
            kw["min_p"] = float(hints["min_p"])
        if hints.get("repetition_penalty") is not None:
            kw["repetition_penalty"] = float(hints["repetition_penalty"])
    return kw


if AVAILABLE:
    import spaces

    @spaces.GPU(duration=GPU_SECONDS)
    def _generate_on_gpu(chat, prefill, seed, kw, max_new_tokens):
        import torch
        torch.manual_seed(seed)
        torch.cuda.manual_seed_all(seed)
        template_kw = {"enable_thinking": False} if "qwen3" in MODEL_ID.lower() else {}
        if prefill is not None:
            text = tokenizer.apply_chat_template(chat, tokenize=False, continue_final_message=True, **template_kw)
        else:
            text = tokenizer.apply_chat_template(chat, tokenize=False, add_generation_prompt=True, **template_kw)
        ids = tokenizer(text, return_tensors="pt", add_special_tokens=False).to("cuda")
        with torch.no_grad():
            out = model.generate(**ids, max_new_tokens=max_new_tokens, pad_token_id=tokenizer.eos_token_id, **kw)
        return tokenizer.decode(out[0][ids["input_ids"].shape[1]:], skip_special_tokens=True)


def generate(messages, seed, hints=None, max_new_tokens=None):
    """Generate a reply for a canonical message list. Returns (text, shaped messages, prefill), or
    (None, shaped, prefill) when no GPU is available. The seed seeds the sampler (torch.manual_seed)."""
    chat, prefill = shape(messages)
    if not AVAILABLE:
        return None, chat, prefill
    n = min(max_new_tokens or MAX_NEW_TOKENS, MAX_NEW_TOKENS)
    text = _generate_on_gpu(chat, prefill, int(seed), sampling_kwargs(hints), n)
    return text, chat, prefill
