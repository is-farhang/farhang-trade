"""Fetch separate headline snapshots for every active trading asset."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import requests

from config import ACTIVE_ASSETS, API_TIMEOUT_SECONDS
from json_store import atomic_write_json

NEWS_FILE = Path("news_snapshot.json")
BING_NEWS_URL = "https://www.bing.com/news/search"
NEWS_QUERIES = {
    "GOLD": ("gold price", "XAUUSD", "gold Federal Reserve"),
}
GOLD_QUERY = " OR ".join(NEWS_QUERIES["GOLD"])
NEWS_MAX_AGE_HOURS = 48


def queries_for_asset(asset: str) -> tuple[str, ...]:
    return NEWS_QUERIES.get(asset.upper(), (f'"{asset}" market news',))


def query_for_asset(asset: str) -> str:
    return " OR ".join(queries_for_asset(asset))


def is_mostly_english(title: str) -> bool:
    letters = [character for character in title if character.isalpha()]
    if not letters:
        return False
    latin = sum(
        ("a" <= character.lower() <= "z")
        for character in letters
    )
    return latin / len(letters) >= 0.7


def parse_published_at(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        published_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    return published_at.astimezone(timezone.utc)


def article_is_recent(
    published: str | None,
    *,
    now: datetime | None = None,
) -> bool:
    published_at = parse_published_at(published)
    if published_at is None:
        return False
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    age = reference.astimezone(timezone.utc) - published_at
    return timedelta(minutes=-5) <= age <= timedelta(hours=NEWS_MAX_AGE_HOURS)


def fetch_asset_news(asset: str) -> list[dict[str, str | None]]:
    articles: list[dict[str, str | None]] = []
    seen_titles: set[str] = set()
    fetched_at = datetime.now(timezone.utc)

    for query in queries_for_asset(asset):
        response = requests.get(
            BING_NEWS_URL,
            params={
                "q": query,
                "format": "rss",
                "setlang": "en-US",
                "cc": "US",
            },
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=API_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        root = ET.fromstring(response.content)

        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            published = item.findtext("pubDate")
            normalized_title = " ".join(title.lower().split())
            if (
                not title
                or not is_mostly_english(title)
                or not article_is_recent(published, now=fetched_at)
                or normalized_title in seen_titles
            ):
                continue
            seen_titles.add(normalized_title)
            articles.append(
                {
                    "title": title,
                    "link": item.findtext("link"),
                    "published": published,
                }
            )

    articles.sort(
        key=lambda article: parse_published_at(article.get("published"))
        or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return articles[:10]


def fetch_gold_news() -> list[dict[str, str | None]]:
    return fetch_asset_news("GOLD")


def main() -> None:
    print("\n" + "=" * 60)
    print("GOLD NEWS AGENT")
    print("=" * 60)
    print("ACTIVE ASSETS:", ACTIVE_ASSETS)

    news_by_asset: dict[str, list[dict[str, str | None]]] = {}
    errors: dict[str, str] = {}

    for configured_asset in ACTIVE_ASSETS:
        asset = str(configured_asset).upper()
        print("\n" + "-" * 60)
        print(asset, "NEWS AGENT")
        print("-" * 60)
        try:
            articles = fetch_asset_news(asset)
        except (requests.RequestException, ET.ParseError) as exc:
            print(asset, "NEWS ERROR:", exc)
            articles = []
            errors[asset] = str(exc)

        news_by_asset[asset] = articles
        for article in articles[:5]:
            print("-", article["title"])
        print(asset, "ARTICLES FOUND:", len(articles))

    snapshot = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "source": "bing_news_rss",
        "max_article_age_hours": NEWS_MAX_AGE_HOURS,
        "active_assets": [str(asset).upper() for asset in ACTIVE_ASSETS],
        "query": GOLD_QUERY,
        "queries": {
            str(asset).upper(): query_for_asset(str(asset))
            for asset in ACTIVE_ASSETS
        },
        "errors": errors,
        "news": news_by_asset,
    }
    atomic_write_json(NEWS_FILE, snapshot)
    print("\nSaved:", NEWS_FILE)


if __name__ == "__main__":
    main()
