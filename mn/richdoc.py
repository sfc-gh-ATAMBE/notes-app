"""Bounded, versioned Tiptap documents; never store or render arbitrary HTML."""
import json
import re
import math
import uuid
from urllib.parse import urlsplit

MAX_BYTES = 200_000
EMPTY = {"type": "doc", "content": [{"type": "paragraph"}]}
BLOCKS = {"paragraph", "heading", "bulletList", "orderedList", "taskList", "blockquote", "codeBlock", "image"}
CHILDREN = {
    "doc": BLOCKS, "paragraph": {"text", "hardBreak"}, "heading": {"text", "hardBreak"},
    "bulletList": {"listItem"}, "orderedList": {"listItem"}, "taskList": {"taskItem"},
    "listItem": BLOCKS, "taskItem": BLOCKS, "blockquote": BLOCKS, "codeBlock": {"text"},
    "text": set(), "hardBreak": set(), "image": set(),
}
IMAGE_ATTRS = {"asset", "alt", "caption", "width", "height"}


def image_attrs(attrs):
    """Local asset reference only; a src/URL is never persisted (derived at render)."""
    if set(attrs) - IMAGE_ATTRS or not isinstance(attrs.get("asset"), str) or not re.fullmatch(r"[0-9a-f]{32}", attrs["asset"]):
        raise ValueError("Invalid image node")
    if not isinstance(attrs.get("alt", ""), str) or len(attrs.get("alt", "")) > 500:
        raise ValueError("Invalid image alt text")
    if attrs.get("caption") is not None and (not isinstance(attrs["caption"], str) or len(attrs["caption"]) > 1000):
        raise ValueError("Invalid image caption")
    for field in ("width", "height"):
        value = attrs.get(field)
        if value is not None and (type(value) is not int or not 1 <= value <= 8192):
            raise ValueError("Invalid image dimensions")


def image_text(attrs):
    """Plain text for overviews/emptiness: an image-only document is never blank."""
    parts = [value.strip() for value in (attrs.get("alt") or "", attrs.get("caption") or "") if value and value.strip()]
    return " - ".join(dict.fromkeys(parts)) or "[Image]"


def safe_url(value):
    if not isinstance(value, str) or len(value) > 4096 or re.search(r"[\s\x00-\x1f\x7f]", value):
        return False
    from .context_refs import internal_ref
    if internal_ref(value):
        return True
    try:
        url = urlsplit(value)
        return (url.scheme.lower() in ("http", "https") and bool(url.hostname) and not url.username and not url.password
                or url.scheme.lower() == "mailto" and bool(url.path) and not url.netloc)
    except ValueError:
        return False


def validate(document):
    try:
        encoded = json.dumps(document, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("Invalid rich document") from exc
    if len(encoded.encode()) > MAX_BYTES:
        raise ValueError("Rich document exceeds 200 KB")
    count = 0
    block_ids = set()

    def visit(node, parent=None, depth=0):
        nonlocal count
        count += 1
        if count > 10000 or depth > 32 or not isinstance(node, dict):
            raise ValueError("Rich document too complex")
        kind = node.get("type")
        if kind not in CHILDREN or parent and kind not in CHILDREN[parent]:
            raise ValueError("Unsupported rich node or nesting")
        if set(node) - {"type", "attrs", "content", "marks", "text"}:
            raise ValueError("Unsupported rich fields")
        attrs = node.get("attrs", {})
        if not isinstance(attrs, dict):
            raise ValueError("Invalid node attributes")
        allowed = {"heading": {"level"}, "orderedList": {"start", "type"}, "taskItem": {"checked"}, "codeBlock": {"language"}}.get(kind, set())
        if kind in {'paragraph', 'heading', 'codeBlock'}:
            allowed |= {'blockId', 'timing', 'provenance'}
            block_id = attrs.get('blockId')
            if block_id is not None:
                try:
                    if not isinstance(block_id, str) or str(uuid.UUID(block_id)) != block_id or block_id in block_ids:
                        raise ValueError('Invalid or duplicate block ID')
                except (ValueError, AttributeError) as exc:
                    raise ValueError('Invalid or duplicate block ID') from exc
                block_ids.add(block_id)
            timings = [attrs['timing']] if attrs.get('timing') is not None else []
            provenance = attrs.get('provenance') or []
            if not isinstance(provenance, list) or len(provenance) > 100:
                raise ValueError('Invalid block provenance')
            timings += provenance
            for timing in timings:
                if not block_id or not isinstance(timing, dict) or set(timing) - {'kind', 'authoredAt', 'offset', 'legacyNoteId', 'workstreamId', 'sourceRefs'}:
                    raise ValueError('Invalid timing metadata')
                if timing.get('kind') not in {'recording', 'authored', 'legacy', 'generated'}:
                    raise ValueError('Invalid timing kind')
                if 'sourceRefs' in timing:
                    from .context_refs import parse
                    refs = timing['sourceRefs']
                    if timing['kind'] != 'generated' or not isinstance(refs, list) or len(refs) > 100:
                        raise ValueError('Invalid generated provenance')
                    for ref in refs:
                        parse(ref)
                for field in ('authoredAt', 'offset'):
                    value = timing.get(field)
                    if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1e12):
                        raise ValueError('Invalid timing number')
                if timing.get('authoredAt') is None or timing['kind'] == 'recording' and timing.get('offset') is None:
                    raise ValueError('Missing timing metadata')
                if 'legacyNoteId' in timing and (timing['kind'] != 'legacy' or type(timing['legacyNoteId']) is not int or timing['legacyNoteId'] < 1):
                    raise ValueError('Invalid legacy identity')
                if timing.get('workstreamId') is not None and (not isinstance(timing['workstreamId'], str) or len(timing['workstreamId']) > 200):
                    raise ValueError('Invalid timing workstream')
        if kind == "image":
            image_attrs(attrs)
            allowed = IMAGE_ATTRS
        if set(attrs) - allowed:
            raise ValueError("Unsupported node attributes")
        if kind == "heading" and (type(attrs.get("level")) is not int or attrs["level"] not in (1, 2, 3)):
            raise ValueError("Heading level must be 1-3")
        if kind == "orderedList" and (type(attrs.get("start", 1)) is not int or not 1 <= attrs.get("start", 1) <= 100000):
            raise ValueError("Invalid list start")
        if kind == "orderedList" and attrs.get("type") not in (None, "1", "a", "A", "i", "I"):
            raise ValueError("Invalid list type")
        if kind == "taskItem" and type(attrs.get("checked")) is not bool:
            raise ValueError("Invalid checklist state")
        if kind == "codeBlock" and attrs.get("language") is not None and (not isinstance(attrs["language"], str) or len(attrs["language"]) > 40):
            raise ValueError("Invalid code language")
        if kind == "text":
            if not isinstance(node.get("text"), str) or not node["text"] or "content" in node or attrs:
                raise ValueError("Invalid rich text")
        elif "text" in node:
            raise ValueError("Text is only allowed on text nodes")
        marks = node.get("marks", [])
        if not isinstance(marks, list) or len(marks) > 5 or marks and kind != "text":
            raise ValueError("Invalid text marks")
        seen = set()
        for mark in marks:
            if not isinstance(mark, dict) or set(mark) - {"type", "attrs"}:
                raise ValueError("Invalid text mark")
            name = mark.get("type")
            if name not in {"bold", "italic", "underline", "code", "link", "citation"} or name in seen:
                raise ValueError("Unsupported text mark")
            seen.add(name)
            values = mark.get("attrs", {})
            if not isinstance(values, dict):
                raise ValueError("Invalid mark attributes")
            if name == "link":
                if set(values) - {"href", "target", "rel", "class", "title"} or not safe_url(values.get("href")):
                    raise ValueError("Unsafe link")
                if values.get("target") not in (None, "_blank") or values.get("rel") not in (None, "noopener noreferrer nofollow", "noopener noreferrer") or values.get("class") is not None or values.get("title") is not None:
                    raise ValueError("Unsupported link attributes")
            elif name == "citation":
                citation_attrs(values)
            elif values:
                raise ValueError("Unsupported mark attributes")
        content = node.get("content", [])
        if not isinstance(content, list) or content and not CHILDREN[kind]:
            raise ValueError("Invalid content")
        if kind in {"doc", "bulletList", "orderedList", "taskList", "listItem", "taskItem", "blockquote"} and not content:
            raise ValueError("Empty container")
        if kind in {"listItem", "taskItem"} and (not isinstance(content[0], dict) or content[0].get("type") != "paragraph"):
            raise ValueError("List items must start with a paragraph")
        for child in content:
            visit(child, kind, depth + 1)

    if not isinstance(document, dict) or document.get("type") != "doc":
        raise ValueError("Rich document must be a doc")
    visit(document)
    return document


CITATION_STATUSES = ("cited", "assumption", "unverified")


def citation_attrs(values):
    """Claim marker: opaque citation record IDs only; never prose, numbers or URLs."""
    if set(values) - {"ids", "status"} or values.get("status", "cited") not in CITATION_STATUSES:
        raise ValueError("Invalid citation mark")
    ids = values.get("ids") or ""
    if not isinstance(ids, str):
        raise ValueError("Invalid citation mark")
    parts = ids.split(" ") if ids else []
    if values.get("status", "cited") == "cited":
        if not parts or len(parts) > 8 or len(set(parts)) != len(parts) or not all(re.fullmatch(r"[0-9a-f]{32}", part) for part in parts):
            raise ValueError("Invalid citation IDs")
    elif parts:
        raise ValueError("Assumption/unverified claims carry no citation IDs")
    return parts


def citation_numbers(document):
    """Endnote numbers derive from document order at render time, never stored prose."""
    numbers = {}

    def visit(node):
        for mark in node.get("marks", []):
            if mark.get("type") == "citation":
                for key in citation_attrs(mark.get("attrs", {})):
                    numbers.setdefault(key, len(numbers) + 1)
        for child in node.get("content", []):
            visit(child)
    visit(document)
    return numbers


def citation_suffix(marks, numbers):
    for mark in marks:
        if mark["type"] == "citation":
            attrs = mark.get("attrs", {})
            status = attrs.get("status", "cited")
            if status != "cited":
                return " [" + status + "]"
            return "".join("[" + str(numbers[key]) + "]" for key in citation_attrs(attrs))
    return ""


def _inline(text):
    """Convert legacy inline Markdown, retaining literal unsupported syntax and unsafe links."""
    pattern = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)|\*\*(.+?)\*\*|\+\+(.+?)\+\+|\*([^*\n]+)\*|`([^`\n]+)`")
    nodes, at = [], 0
    for match in pattern.finditer(text):
        if match.start() > at:
            nodes.append({"type": "text", "text": text[at:match.start()]})
        if match[1] and match.start() and text[match.start() - 1] == "!":
            # Markdown images (remote or local) never become nodes or links on import.
            children, mark = [{"type": "text", "text": match[0]}], None
        elif match[1] and safe_url(match[2]):
            children, mark = _inline(match[1]), {"type": "link", "attrs": {"href": match[2]}}
        elif match[1]:
            children, mark = [{"type": "text", "text": match[0]}], None
        else:
            index = next(i for i in range(3, 7) if match[i] is not None)
            children = _inline(match[index]) if index != 6 else [{"type": "text", "text": match[index]}]
            mark = {"type": {3: "bold", 4: "underline", 5: "italic", 6: "code"}[index]}
        for child in children:
            if mark:
                child.setdefault("marks", []).append(mark)
            nodes.append(child)
        at = match.end()
    if at < len(text):
        nodes.append({"type": "text", "text": text[at:]})
    return nodes


def from_markdown(text):
    # Legacy notes used an inline subset. Keep all lines exactly; richer blocks are parsed on new exports.
    blocks, code = [], None
    for line in str(text).split("\n"):
        if line.startswith("```"):
            if code is not None:
                blocks.append({"type": "codeBlock", "content": [{"type": "text", "text": "\n".join(code)}]} if code else {"type": "codeBlock"})
                code = None
            else:
                code = []
            continue
        if code is not None:
            code.append(line)
            continue
        heading = re.match(r"^(#{1,3}) (.*)$", line)
        item = re.match(r"^(?:[-*] (?:\[([ xX])\] )?|([0-9]+)\. )(.*)$", line)
        if heading:
            blocks.append({"type": "heading", "attrs": {"level": len(heading[1])}, "content": _inline(heading[2])})
        elif item:
            kind = "taskList" if item[1] is not None else "orderedList" if item[2] else "bulletList"
            node = {"type": "taskItem" if kind == "taskList" else "listItem", "content": [{"type": "paragraph", "content": _inline(item[3])}]}
            if kind == "taskList":
                node["attrs"] = {"checked": item[1].lower() == "x"}
            if blocks and blocks[-1]["type"] == kind:
                blocks[-1]["content"].append(node)
            else:
                blocks.append({"type": kind, "content": [node], **({"attrs": {"start": int(item[2])}} if kind == "orderedList" else {})})
        elif line.startswith("> "):
            blocks.append({"type": "blockquote", "content": [{"type": "paragraph", "content": _inline(line[2:])}]})
        else:
            blocks.append({"type": "paragraph", "content": _inline(line)})
    if code is not None:
        blocks.append({"type": "paragraph", "content": _inline("```\n" + "\n".join(code))})
    return {"type": "doc", "content": blocks or [{"type": "paragraph"}]}


def to_markdown(document, plain=False, annotations=False, asset_paths=None):
    validate(document)
    numbers = citation_numbers(document)
    # One marker per claim: a claim split across adjacent text nodes (e.g. bold
    # inside it) renders its numbers once, after the last fragment.
    suppress = set()

    def claim(node):
        return next((mark for mark in node.get("marks", []) if mark["type"] == "citation"), None) if node.get("type") == "text" else None

    def scan(node):
        children = node.get("content", [])
        for left, right in zip(children, children[1:]):
            if claim(left) is not None and claim(left) == claim(right):
                suppress.add(id(left))
        for child in children:
            scan(child)
    scan(document)

    def render(node):
        rendered = render_node(node)
        attrs = node.get('attrs', {})
        if annotations and node['type'] in {'paragraph', 'heading', 'codeBlock'} and attrs.get('timing'):
            metadata = json.dumps({field: attrs[field] for field in ('blockId', 'timing', 'provenance') if attrs.get(field) is not None}, ensure_ascii=True).replace('--', '\\u002d\\u002d')
            return rendered + '\n<!-- meeting-block ' + metadata + ' -->'
        return rendered

    def render_node(node):
        kind, children = node["type"], node.get("content", [])
        if kind == "text":
            text = node["text"]
            suffix = "" if id(node) in suppress else citation_suffix(node.get("marks", []), numbers)
            if plain:
                return text + suffix
            marks = node.get("marks", [])
            if any(mark["type"] == "code" for mark in marks):
                fence = "`" * (max((len(x) for x in re.findall(r"`+", text)), default=0) + 1)
                text = fence + " " + text + " " + fence
            else:
                text = re.sub(r"([\\`*_\[\]<>#+])", r"\\\1", text)
            for mark in marks:
                name = mark["type"]
                if name in {"bold", "italic", "underline"}:
                    delimiter = {"bold": "**", "italic": "*", "underline": "++"}[name]
                    text = delimiter + text + delimiter
                elif name == "link":
                    url = mark["attrs"]["href"].replace("(", "%28").replace(")", "%29")
                    text = f"[{text}]({url})"
            return text + suffix
        if kind == "hardBreak":
            return "\n" if plain else "  \n"
        if kind == "image":
            attrs = node["attrs"]
            if plain:
                return image_text(attrs)
            alt = re.sub(r"([\\\[\]])", r"\\\1", re.sub(r"\s+", " ", attrs.get("alt") or ""))
            path = (asset_paths or {}).get(attrs["asset"], "assets/" + attrs["asset"])
            caption = re.sub(r"([\\`*_\[\]<>#+])", r"\\\1", re.sub(r"\s+", " ", attrs.get("caption") or "").strip())
            return f"![{alt}]({path})" + (f"\n*{caption}*" if caption else "")
        inner = "".join(map(render, children))
        if kind in {"paragraph", "heading"}:
            return ("#" * node.get("attrs", {}).get("level", 1) + " " if kind == "heading" and not plain else "") + inner
        if kind == "codeBlock":
            fence = "`" * max(3, max((len(x) + 1 for x in re.findall(r"`+", inner)), default=3))
            return inner if plain else fence + "\n" + inner + "\n" + fence
        if kind == "blockquote":
            inner = "\n\n".join(map(render, children))
            return inner if plain else "\n".join("> " + line for line in inner.split("\n"))
        if kind in {"bulletList", "orderedList", "taskList"}:
            lines = []
            for index, child in enumerate(children, node.get("attrs", {}).get("start", 1)):
                prefix = f"{index}. " if kind == "orderedList" else "- "
                if kind == "taskList":
                    prefix += "[x] " if child["attrs"]["checked"] else "[ ] "
                lines.append(prefix + render(child).replace("\n", "\n  "))
            return "\n".join(lines)
        return "\n\n".join(map(render, children))

    return render(document)
