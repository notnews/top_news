import json
from pathlib import Path

import pytest

from top_news import cli, fetch, store

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("host", ["abcnews.com", "abcnews.go.com"])
def test_normalization(host):
    assert fetch.normalize_url(f"https://{host}/a?q=1#b") == f"https://{host}/a"


def test_store_preserves_history_and_deduplicates(tmp_path):
    path = tmp_path / "urls.json"
    store.write(path, ["https://example.com/a?old=1"])
    assert store.update(
        path, ["https://example.com/a?new=2", "https://example.com/b"]
    ) == (1, 2)
    assert store.load(path) == ["https://example.com/a?old=1", "https://example.com/b"]
    assert len(path.read_text().splitlines()) == 4
    assert not list(tmp_path.glob("*.part"))
    before = path.read_bytes()
    assert store.update(path, ["https://example.com/b"])[0] == 0
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("kind", "file"), [("rss", "rss.xml"), ("news_sitemap", "sitemap.xml")]
)
def test_parsers(kind, file):
    assert fetch.parse_feed((FIXTURES / file).read_bytes(), kind)


@pytest.mark.parametrize("payload", [b"<html>error</html>", b"<rss><channel/></rss>"])
def test_bad_feed(payload):
    with pytest.raises(ValueError, match=r"malformed|no URLs"):
        fetch.parse_feed(payload, "rss")


def test_cli_partial_and_total_failure(tmp_path, monkeypatch):
    def fake(session, site):
        if site is cli.SITES["cnn"]:
            raise ValueError("down")
        return ["https://example.com/a"]

    monkeypatch.setattr(fetch, "fetch_site", fake)
    assert cli.update(tmp_path, ["cnn", "abc"]) == 0
    assert cli.update(tmp_path, ["cnn"]) == 1
    assert json.loads((tmp_path / "abc_urls.json").read_text()) == [
        "https://example.com/a"
    ]


def test_invalid_historical_values_do_not_block_updates(tmp_path):
    path = tmp_path / "urls.json"
    store.write(path, ["", "/historical-relative"])
    assert store.update(path, ["https://example.com/new"]) == (1, 3)
    assert store.load(path)[:2] == ["", "/historical-relative"]


@pytest.mark.parametrize(
    ("route", "field"),
    [
        ("npr.org/templates/story/story.php", "storyId"),
        ("www.npr.org/templates/story/story.php", "storyId"),
        ("abcnews.go.com/US/slug/story", "id"),
        ("abcnews.com/US/slug/story", "id"),
    ],
)
def test_story_identifiers_survive_ingest_and_replay(
    tmp_path: Path, route: str, field: str
) -> None:
    path = tmp_path / "urls.json"
    first, second = (
        f"https://{route}?{field}={value}" for value in (1197954685, 1196978785)
    )
    historical = f"{first}&tracking=old"
    store.write(path, [historical])
    payload = (
        "<rss version='2.0'><channel>"
        f"<item><link>{first}#top</link></item>"
        f"<item><link>https://{route}?source=rss&amp;{field}=1196978785</link></item>"
        f"<item><link>{second}</link></item>"
        "</channel></rss>"
    ).encode()
    urls = fetch.parse_feed(payload, "rss")
    assert urls == [first, second]
    assert store.update(path, urls) == (1, 2)
    assert store.load(path) == [historical, second]
    assert store.update(path, urls) == (0, 2)


@pytest.mark.parametrize(
    "path",
    [
        "npr.org/politics/item",
        "abcnews.com/US/item",
        "example.com/templates/story/story.php",
        "example.net/US/slug/story",
    ],
)
def test_no_cross_site_query_exception(path: str) -> None:
    url = f"https://{path}"
    assert fetch.normalize_url(f"{url}?storyId=11&id=22") == url


def test_empty_export_preserves_destination(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "urls.parquet"
    target.write_bytes(b"prior export")
    with pytest.raises(SystemExit) as exc:
        cli.main(["to-parquet", "--directory", str(tmp_path), "--out", str(target)])
    assert exc.value.code == 2
    assert "No URL arrays" in capsys.readouterr().err
    assert target.read_bytes() == b"prior export"


def test_subset_export_warns_and_keeps_history(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import pyarrow.parquet as pq

    path = tmp_path / "cnn_urls.json"
    history = ["", "/relative", "https://example.com/story"]
    store.write(path, history)
    target = tmp_path / "out.parquet"
    assert (
        cli.main(["to-parquet", "--directory", str(tmp_path), "--out", str(target)])
        == 0
    )
    assert pq.read_table(target).to_pydict() == {"site": ["cnn"] * 3, "url": history}
    assert "Missing URL arrays" in caplog.text
    assert "2 historical values" in caplog.text
