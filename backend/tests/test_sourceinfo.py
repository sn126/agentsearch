from agentsearch import sourceinfo as si


def test_web_url_hides_server_paths():
    assert si.web_url("https://docs.google.com/document/d/abc/edit") == "https://docs.google.com/document/d/abc/edit"
    assert si.web_url("file:///Users/x/secret/roadmap.md") is None
    assert si.web_url("/var/data/a.md") is None and si.web_url(None) is None and si.web_url("javascript:alert(1)") is None


def test_label():
    assert si.label("gdrive", "Project plan") == "Drive · Project plan"
    assert si.label("files", "") == "Files · Untitled document"
    assert si.label("files", "", "c:secret/roadmap.md") == "Files · roadmap.md"
