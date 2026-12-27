from tomato.common.settings import ROOT
from tomato.control.ui import FILES


async def test_page_and_its_files_are_served_with_a_strict_policy(api):
    page = await api.get("/admin")
    assert page.status_code == 200
    assert "default-src 'self'" in page.headers["content-security-policy"]
    for name in FILES:
        assert (await api.get(f"/admin/{name}")).status_code == 200
    assert (await api.get("/admin/ui.py")).status_code == 404


async def test_every_page_has_the_theme_switch_and_the_explanations(api):
    pages = [(await api.get(path)).text for path in ("/", "/guide", "/admin")]
    pages.append((ROOT / "agent" / "page.html").read_text())
    for page in pages:
        for name in ("shared.css", "theme.js", "tips.js"):
            assert f'"/admin/{name}"' in page
