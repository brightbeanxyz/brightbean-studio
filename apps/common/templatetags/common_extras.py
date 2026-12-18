import json
import re

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()


@register.simple_tag
def signup_mode():
    """The configured SIGNUP_MODE, so the closed-signup notice can say why."""
    from django.conf import settings

    return settings.SIGNUP_MODE


@register.simple_tag(takes_context=True)
def invite_lapsed(context):
    """Whether the visitor's invitation expired or was used since they followed it."""
    from apps.accounts.signup_links import has_lapsed_invite

    return has_lapsed_invite(context.get("request"))


@register.filter(is_safe=True)
def json_attr(value):
    """Serialize a Python value as a JSON literal safe to embed inside an
    HTML attribute (e.g. Alpine.js x-data).

    json.dumps produces JSON, then HTML-escape covers &, <, >, ", '. The
    browser HTML-decodes the attribute value before the JS engine parses
    it, so Alpine still sees valid JSON.

    Pass Python values (list/dict/None), NOT pre-serialized JSON strings.
    None and empty-string (Django's `string_if_invalid` fallback when a
    template variable like `post.tags` doesn't resolve) both become `[]`,
    matching the prior `|default:'[]'|safe` idiom.
    """
    if value is None or value == "":
        return mark_safe(escape("[]"))
    return mark_safe(escape(json.dumps(value, ensure_ascii=False, default=str)))


@register.inclusion_tag("components/ui_select.html")
def ui_select(
    *,
    model,
    options,
    multiple=False,
    onchange="",
    placeholder="Select",
    value_field="id",
    label_field="",
    icon_field="",
    icon="",
):
    """A styled single/multi select dropdown (Alpine + checkbox/click list).

    A drop-in upgrade for a plain ``<select>`` in an Alpine/HTMX toolbar. The
    panel is ``position: fixed`` (anchored on open) so an ``overflow`` filter
    row can't clip it. Bind it to a property in the enclosing ``x-data`` scope:
    an **array** when ``multiple`` (empty = "all"), otherwise a **string**.

    Params:
      model        Alpine expression holding the selection, e.g. "filters.status".
      options      iterable of model instances, or ``{"value","label","icon"}`` dicts.
      multiple     checkbox multi-select (True) vs single-select (False).
      onchange     Alpine expression run after a change, e.g. "reloadTab()".
      placeholder  trigger label shown when nothing is selected.
      value_field / label_field / icon_field
                   attribute names read off model instances (ignored for dicts).
                   ``icon_field`` is read as a platform code and rendered as a
                   per-option badge.
      icon         leading glyph for the trigger itself — one of
                   status / channel / tag / clock (see components/_filter_icon.html).
                   Omit for no icon.
    """
    norm = []
    for o in options:
        if isinstance(o, dict):
            value, label, opt_icon = o.get("value"), o.get("label"), o.get("icon")
        elif isinstance(o, (tuple, list)) and len(o) >= 2:
            # (value, label) pairs, e.g. Django `choices`.
            value, label, opt_icon = o[0], o[1], None
        elif isinstance(o, str):
            value = label = o
            opt_icon = None
        else:
            value = getattr(o, value_field, None)
            label = getattr(o, label_field) if label_field else str(o)
            opt_icon = getattr(o, icon_field, None) if icon_field else None
        norm.append({"value": str(value) if value is not None else "", "label": label, "icon": opt_icon})

    return {
        "model": model,
        "options": norm,
        # value+label only, for the Alpine trigger-label lookup in single mode.
        "options_js": [{"value": o["value"], "label": str(o["label"])} for o in norm],
        "multiple": bool(multiple),
        "onchange": onchange,
        "placeholder": placeholder,
        "icon": icon,
    }


# Inline styles, not Tailwind classes: the stylesheet is built from the
# templates only, so a class that appears just here would not exist in it.
_DISCORD_LINK_HTML = r'<span style="color:#00a8fc">\1</span>'
_DISCORD_CODE_RE = re.compile(r"`([^`\n]+)`")
_DISCORD_INLINE = (
    (re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)"), _DISCORD_LINK_HTML),
    (re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*"), r"<strong>\1</strong>"),
    (re.compile(r"__(?=\S)(.+?)(?<=\S)__"), r"<u>\1</u>"),
    (re.compile(r"~~(?=\S)(.+?)(?<=\S)~~"), r"<s>\1</s>"),
    (re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])"), r"<em>\1</em>"),
    (re.compile(r"(?<![\w_])_(?=[^\s_])(.+?)(?<=[^\s_])_(?![\w_])"), r"<em>\1</em>"),
    (re.compile(r"(?<![\w/\">])(https?://[^\s<]+)"), _DISCORD_LINK_HTML),
)
_DISCORD_PING_RE = re.compile(r"(?<!\w)@(everyone|here)\b")
_DISCORD_HEADING_RE = re.compile(r"^(#{1,3}) +(.+)$")
_DISCORD_PING_HTML = r'<span style="border-radius:3px;background:rgba(88,101,242,.4);padding:0 2px;font-weight:500;color:#c9cdfb">@\1</span>'
_DISCORD_CODE_HTML = '<code style="border-radius:3px;background:#1e1f22;padding:0 4px;font-size:12px">{}</code>'


@register.filter
def discord_preview(value, pings=False):
    """Render a message roughly as Discord will show it, for the composer preview.

    Covers what people use in an announcement: bold, italic, underline,
    strikethrough, inline code, headings, links and, when ``pings`` is true,
    @everyone and @here. The text is escaped first and only fixed tags are
    added around it, so nothing the author typed reaches the page as markup.
    """
    lines = []
    for raw_line in str(value or "").replace("\x00", "").split("\n"):
        heading = _DISCORD_HEADING_RE.match(raw_line)
        text = heading.group(2) if heading else raw_line
        # Code spans are set aside so their contents are left alone.
        spans: list[str] = []

        def stash(match, spans=spans):
            spans.append(match.group(1))
            return f"\x00{len(spans) - 1}\x00"

        html = str(escape(_DISCORD_CODE_RE.sub(stash, text)))
        for pattern, replacement in _DISCORD_INLINE:
            html = pattern.sub(replacement, html)
        if pings:
            html = _DISCORD_PING_RE.sub(_DISCORD_PING_HTML, html)
        for index, span in enumerate(spans):
            html = html.replace(f"\x00{index}\x00", _DISCORD_CODE_HTML.format(escape(span)))
        if heading:
            size = {1: 17, 2: 15, 3: 14}[len(heading.group(1))]
            html = f'<span style="font-size:{size}px;font-weight:700;color:#fff">{html}</span>'
        lines.append(html)
    return mark_safe("\n".join(lines))  # noqa: S308 - escaped above; only fixed tags are added
