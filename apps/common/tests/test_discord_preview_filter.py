"""The composer's Discord preview: formatting in, nothing else."""

import pytest

from apps.common.templatetags.common_extras import discord_preview


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("**bold** and *italic*", "<strong>bold</strong> and <em>italic</em>"),
        ("__under__ ~~gone~~ _soft_", "<u>under</u> <s>gone</s> <em>soft</em>"),
        ("2 * 3 * 4 and snake_case_name", "2 * 3 * 4 and snake_case_name"),
        ("line one\nline two", "line one\nline two"),
    ],
)
def test_formatting(text, expected):
    assert discord_preview(text) == expected


def test_a_heading_is_only_a_heading_at_the_start_of_a_line():
    html = discord_preview("# Winter sale\nNot # a heading")
    assert html.startswith('<span style="font-size:17px;font-weight:700;color:#fff">Winter sale</span>')
    assert html.endswith("Not # a heading")


def test_links_are_shown_as_links_without_becoming_ones():
    html = discord_preview("[the sale](https://example.com/sale?a=1&b=2) or https://example.com/x_y_z")
    assert '<span style="color:#00a8fc">the sale</span>' in html
    assert '<span style="color:#00a8fc">https://example.com/x_y_z</span>' in html
    assert "<a" not in html


def test_code_is_left_exactly_as_typed():
    html = discord_preview("run `**not bold** <b>` now")
    assert "**not bold** &lt;b&gt;</code> now" in html
    assert "<strong>" not in html


def test_everyone_is_marked_only_when_it_will_ping():
    assert discord_preview("@everyone hi") == "@everyone hi"
    assert "@everyone</span> hi" in discord_preview("@everyone hi", True)
    assert "</span>" not in discord_preview("mail me@everyone.example", True)


@pytest.mark.parametrize(
    "attack",
    [
        "<script>alert(1)</script>",
        '**<img src=x onerror="alert(1)">**',
        "[x](javascript:alert(1))",
        '[<b>x</b>](https://example.com/"onmouseover="alert(1))',
        '`"><script>alert(1)</script>`',
        "\x000\x00 <i>",
    ],
)
def test_nothing_typed_reaches_the_page_as_markup(attack):
    html = discord_preview(attack, True)
    for raw in ("<script", "<img", "<b>", "<i>", 'onerror="', 'onmouseover="'):
        assert raw not in html
