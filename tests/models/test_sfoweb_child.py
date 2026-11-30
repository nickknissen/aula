"""SfoWebChild reads SFOweb's child picker."""

from aula.models import SfoWebChild


def _picker(*links: str) -> str:
    return f'<html><body><div id="change_child_content">{"".join(links)}</div></body></html>'


def test_from_html_reads_id_name_and_selector_as_the_live_page_encodes_them():
    html = _picker(
        '<a href="#" onclick="submitTopMenuForm(&quot;F_News&quot;, &quot;&quot;, '
        '&quot;11111111|1234567|1&quot;, false);"><img src="x"/> Barn  Et </a>',
        '<a href=\'#\' onclick=\'submitTopMenuForm("F_News", "", "22222222|1234567|2", false);\'>'
        "Barn To</a>",
    )

    assert SfoWebChild.from_html(html) == [
        SfoWebChild(sfoweb_child_id="11111111", name="Barn Et", selector="11111111|1234567|1"),
        SfoWebChild(sfoweb_child_id="22222222", name="Barn To", selector="22222222|1234567|2"),
    ]


def test_a_page_without_a_child_picker_has_no_children():
    assert SfoWebChild.from_html("<html><body><p>Nyheder</p></body></html>") == []


def test_links_that_do_not_switch_child_are_ignored():
    html = _picker(
        "<a href='#' onclick=\"submitSubMenuForm('F_Holidays', '/guardian/holidays')\">Ferie</a>"
    )

    assert SfoWebChild.from_html(html) == []
