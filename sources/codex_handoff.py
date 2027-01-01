"""Read the last Codex compaction on a caller-selected history, without opening files."""
from collections import Counter
import re

from sources import anchored_transcript as anchored, codex
from sources.agent_handoff import Item, result_text


def _array(data, field):
    value = data.get(field)
    return value if isinstance(value, list) else []


def _injected(text):
    return anchored._is_injected(text) or text.startswith(("<subagent_notification>", "<turn_aborted>", "<skill>"))


def _message(payload):
    """Keep the reader's author checks, including unrecognized client metadata."""
    role = payload.get("role")
    if role == "assistant":
        kind = "commentary" if payload.get("phase") == "commentary" else "assistant"
        return kind, anchored._msg_text(payload.get("content") or "").strip()
    if role != "user":
        return None, ""
    key = "internal_chat_message_metadata_passthrough"
    meta = payload.get(key) or {}
    kinds = meta.get("content_item_kinds") if isinstance(meta, dict) else None
    content = payload.get("content") or ""
    if isinstance(kinds, list) and isinstance(content, list) and len(kinds) == len(content):
        # The client's image wrappers are not part of the human's text.
        pairs = [(k, block) for k, block in zip(kinds, content) if k != "images.wrapper"]
        payload = {**payload, key: {**meta, "content_item_kinds": [k for k, _ in pairs]},
                   "content": [block for _, block in pairs]}
    text, author = codex._reader_user_text(payload)
    if kinds is None:
        _, human = anchored._codex_user_parts(content)
        text = human.strip() or ("[image]" if "[image]" in text else "")
    return ("user" if author == "user" and not _injected(text) else "context"), text


def _output(payload, calls):
    value = payload.get("output")
    name = payload.get("name") or calls.get(payload.get("call_id"))
    text = anchored._msg_text(value) if isinstance(value, list) else value
    text = anchored._clean_output(text) if text is not None else ""
    text = result_text(text)
    # Codex also uses an explicit process header ahead of unstructured stdout.
    failed = re.match(r"Process exited with code -?[1-9][0-9]*(?:\n|$)", text)
    kind = "error" if failed or anchored._codex_output_is_error(value) else "result"
    return kind, (f"{name}: " if name else "") + (text or "[empty]")


def _tail(rows):
    calls = {}
    for row in rows:
        record = row["record"]
        p = record.get("payload") or {}
        if record.get("type") not in ("response_item", "event_msg"):
            continue
        t = p.get("type")
        if record["type"] == "event_msg":
            if t not in ("turn_aborted", "error"):
                continue
            kind = "event" if t == "turn_aborted" else "error"
            text = (t + " " + str(p.get("message") or "")).strip()
        elif t == "message":
            kind, text = _message(p)
        elif t == "agent_message":
            kind, text = "context", anchored._msg_text(p.get("content") or "")
        elif t in ("function_call", "custom_tool_call", "web_search_call"):
            name = p.get("name") or t
            if p.get("call_id"):
                calls[p["call_id"]] = name
            args = p.get("input") or p.get("arguments") or p.get("action")
            kind, text = "call", f"{name}: {anchored._fc_summary(name, args)}"
        elif t in ("function_call_output", "custom_tool_call_output"):
            kind, text = _output(p, calls)
        else:
            continue
        if text:
            yield Item(row["path"], row["line"], kind, text, tool_id=p.get("call_id") or "")


def _key(value, default, name="id"):
    mid = value.get(name)
    return mid if isinstance(mid, str) and mid else default


def _merge(earlier, additions):
    """Place missing messages before the next shared ID. Keep physical order on conflicts."""
    before, pending, merged = {}, {}, {}
    # Legacy copies without IDs can match by occurrence within a different layer only.
    occurrences = Counter((it.kind, it.text) for it in earlier.values() if it)
    for key, (item, partial) in additions.items():
        if key in earlier:
            current = earlier[key]
            if not current or (not partial and item.kind == current.kind and len(item.text) > len(current.text)):
                earlier[key] = item
            if pending:
                before[key], pending = pending, {}
        elif not isinstance(key, str) and occurrences[item.kind, item.text]:
            occurrences[item.kind, item.text] -= 1
        else:
            pending[key] = item
    for key, item in earlier.items():
        merged.update(before.get(key, {}))
        merged[key] = item
    merged.update(pending)
    return merged


def _retained(retained):
    records = []
    for key, kind in (("user_messages", "user"), ("assistant_messages", "assistant")):
        for index, value in enumerate(_array(retained, key)):
            if not isinstance(value, dict) or not isinstance(value.get("text"), str):
                continue
            if kind == "assistant" and value.get("phase") != "final_answer":
                continue
            records.append((value, key, index, kind))
    return sorted(records, key=lambda v: v[0]["order"] if type(v[0].get("order")) is int else 0)


def _rollback(record):
    return record.get("type") == "event_msg" and (record.get("payload") or {}).get("type") == "thread_rolled_back"


def collect(rows, branch=False):
    """Merge three views of earlier speech by message ID and append the live suffix.

    In a branch the replacement can include material from the excluded parent. Only
    entries with IDs already seen on this branch can be attributed to its own history.
    """
    for cut in range(len(rows) - 1, -1, -1):
        record = rows[cut]["record"]
        if record.get("type") == "compacted":
            break
        if _rollback(record):
            return None
    else:
        return None
    p = record.get("payload")
    if not isinstance(p, dict):
        return None
    replacement = _array(p, "replacement_history")
    retained = p.get("retained_context")
    retained = retained if isinstance(retained, dict) else {}
    summary = p["message"].strip() if isinstance(p.get("message"), str) and not branch else ""
    row = rows[cut]
    path, line = row["path"], row["line"]
    earlier, blocked = {}, set()
    for i in range(cut):
        entry = rows[i]
        record = entry["record"]
        if _rollback(record):
            # The earlier prompts may include revoked requests. Keep the ordinary
            # transcript with its explicit rollback marker rather than rejoin them.
            return None
        if record.get("type") != "response_item":
            continue
        value = record.get("payload") or {}
        key = _key(value, i)
        if value.get("type") in ("custom_tool_call_output", "function_call_output"):
            # Preserve the position, but only bring its body back if Codex retained it.
            earlier[key] = None
        elif value.get("type") == "message":
            kind, text = _message(value)
            if kind in ("user", "assistant") and text:
                earlier[key] = Item(entry["path"], entry["line"], kind, text, prior=True)
            else:
                blocked.add(key)

    encrypted = False
    copies = {}
    for i, value in enumerate(replacement):
        if not isinstance(value, dict):
            continue
        if value.get("type") == "compaction":
            encrypted |= bool(value.get("encrypted_content"))
            continue
        key = _key(value, ("replacement", i))
        if key in blocked or (branch and key not in earlier):
            continue
        if value.get("type") == "message":
            kind, text = _message(value)
        elif value.get("type") in ("function_call_output", "custom_tool_call_output"):
            kind, text = _output(value, {})
        else:
            continue
        if kind not in ("user", "assistant", "result", "error") or not text or text == summary:
            blocked.add(key)
            continue
        copies[key] = Item(path, line, kind, text, f"payload.replacement_history.{i}", prior=True), False

    earlier = _merge(earlier, copies)
    incomplete = any(retained.get(key) for key in ("incomplete", "user_messages_incomplete",
                                                    "assistant_messages_incomplete"))
    extras = {}
    for value, field, index, kind in _retained(retained):
        key = _key(value, (field, index), "message_id")
        if key in blocked or (branch and not earlier.get(key)):
            continue
        text = value["text"].strip()
        if not text or (kind == "user" and _injected(text)) or text == summary:
            continue
        partial = value.get("complete") is False
        if partial:
            incomplete = True
            text += " [partial in source]"
        selector = f"payload.retained_context.{field}.{index}"
        extras[key] = Item(path, line, kind, text, selector, prior=True), partial

    if not (summary or encrypted or copies or extras):
        return None
    items = [item for item in _merge(earlier, extras).values() if item]
    if summary:
        items.append(Item(path, line, "summary", summary, "payload.message", prior=True))
    items.append(Item(path, line, "boundary", "Latest Codex compaction"))
    items.extend(_tail(rows[cut + 1:]))
    notes = ["Codex partial reconstruction from readable history"]
    if encrypted:
        notes.append("encrypted summary unavailable")
    if incomplete:
        notes.append("retained messages incomplete")
    if branch:
        notes.append("snapshot limited to branch IDs")
    return items, "; ".join(notes)
