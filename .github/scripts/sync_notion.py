import argparse
import json
import os
import re
import sys
import tempfile
import time
from html import unescape
from pathlib import Path
from shutil import copyfileobj
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID


API_VERSION = "2026-12-01"
PUBLISH_STATUS = "Done"
FENCE = re.compile(r"^[ \t]*(?P<marker>`{3,}|~{3,})(?P<info>.*)$")
MARKDOWN_IMAGE = re.compile(
    r"(?P<prefix>^[ \t]*!\[(?:\\.|[^\]\\\r\n])*\]\()"
    r"(?P<url><https://[^>\r\n]+>|https://[^\s)]+)",
    re.MULTILINE,
)
NOTION_IMAGE = re.compile(
    r"^(?P<indent>[ \t]*)<image\b(?P<attributes>[^>]*?)(?:/>|>(?P<caption>.*?)</image>)",
    re.DOTALL | re.MULTILINE,
)
IMAGE_EXTENSIONS = {
    "image/avif": ".avif",
    "image/gif": ".gif",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/svg+xml": ".svg",
    "image/webp": ".webp",
}


def notion_request(token, endpoint, body=None):
    request = Request(
        f"https://api.notion.com/v1/{endpoint}",
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": API_VERSION,
            "Content-Type": "application/json",
        },
    )
    for attempt in range(3):
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)
        except HTTPError as error:
            if attempt < 2 and error.code in (429, 500, 502, 503, 504, 529):
                retry_after = error.headers.get("Retry-After", "")
                delay = min(int(retry_after), 30) if retry_after.isdecimal() else 2**attempt
                time.sleep(delay)
                continue
            hint = {
                401: " Check NOTION_TOKEN.",
                403: " Enable Read content on the Notion connection.",
                404: " Check the data source ID and add the connection to the database.",
            }.get(error.code, "")
            if error.code == 400:
                try:
                    message = json.loads(error.read(4096)).get("message", "")
                except (ValueError, AttributeError):
                    message = ""
                if message:
                    detail = " ".join(message.replace(token, "[redacted]").split())
                    hint = f" {detail[:400]}"
            path = endpoint.split("?", 1)[0]
            raise RuntimeError(f"Notion returned HTTP {error.code} for {path}.{hint}") from None
        except URLError:
            raise RuntimeError("Could not connect to the Notion API.") from None


def published_pages(token, data_source_id):
    data_source = notion_request(token, f"data_sources/{data_source_id}")
    schema = {name.casefold(): prop for name, prop in data_source["properties"].items()}
    status_property = schema.get("status", {})
    if status_property.get("type") != "status":
        raise RuntimeError("The data source must have a property named Status of type Status.")
    options = status_property["status"]["options"]
    if not any(option["name"] == PUBLISH_STATUS for option in options):
        raise RuntimeError(f"Add the {PUBLISH_STATUS} option to Status and select it on the article.")
    status_name = status_property["name"]
    fields = ["title", status_name]
    fields.extend(schema[name]["name"] for name in ("publish date", "tags") if name in schema)
    projection = urlencode({"filter_properties": fields}, doseq=True)
    endpoint = f"data_sources/{data_source_id}/query?{projection}"
    body = {"filter": {"property": status_name, "status": {"equals": PUBLISH_STATUS}}}
    while True:
        result = notion_request(token, endpoint, body)
        if result.get("request_status", {}).get("type") == "incomplete":
            raise RuntimeError("Notion returned an incomplete list of published pages.")
        for page in result["results"]:
            if page["object"] == "page" and not page.get("in_trash"):
                status = page["properties"].get(status_name, {}).get("status") or {}
                if status.get("name") != PUBLISH_STATUS:
                    raise RuntimeError(f"Could not verify the published status of Notion page {page['id']}.")
                yield page
        if not result["has_more"]:
            return
        body["start_cursor"] = result["next_cursor"]


def download_image(url, bundle, stem):
    if urlsplit(url).scheme != "https":
        raise RuntimeError("An image has no HTTPS download URL.")
    try:
        with urlopen(url, timeout=30) as response:
            media_type = response.headers.get_content_type()
            extension = IMAGE_EXTENSIONS.get(media_type)
            if extension is None:
                raise RuntimeError(f"Unsupported Notion image media type: {media_type}.")
            name = f"{stem}{extension}"
            with (bundle / name).open("wb") as image_file:
                copyfileobj(response, image_file)
    except (URLError, TimeoutError):
        raise RuntimeError("Could not download an image from the Notion page.") from None
    return name


def replace_images(markdown, bundle):
    assets = {}

    def download(url):
        url = unescape(url.strip("<>"))
        if url not in assets:
            assets[url] = download_image(url, bundle, f"image-{len(assets) + 1}")
        return assets[url]

    def convert_image_tag(match):
        source = re.search(r'\bsource="([^"]+)"', match["attributes"])
        if source is None:
            raise RuntimeError("An image in the Notion page has no source.")
        caption = " ".join((match["caption"] or "").split())
        caption = re.sub(r"([\\\[\]])", r"\\\1", caption)
        return f"{match['indent']}![{caption}]({download(source[1])})"

    def convert_text(text):
        if re.search(r"(?<!\\)<unknown\b", text):
            raise RuntimeError("Notion returned an unsupported or inaccessible block.")
        text = MARKDOWN_IMAGE.sub(lambda match: match["prefix"] + download(match["url"]), text)
        return NOTION_IMAGE.sub(convert_image_tag, text)

    output = []
    text = []
    fence = ""
    for line in markdown.splitlines(keepends=True):
        match = FENCE.match(line)
        if fence:
            output.append(line)
            if match and match["marker"].startswith(fence) and not match["info"].strip():
                fence = ""
        elif match:
            output.append(convert_text("".join(text)))
            text.clear()
            output.append(line)
            fence = match["marker"]
        else:
            text.append(line)
    output.append(convert_text("".join(text)))
    return "".join(output)


def write_post(token, page, bundle):
    properties = {name.casefold(): prop for name, prop in page["properties"].items()}
    title_parts = next((prop["title"] for prop in properties.values() if prop["type"] == "title"), [])
    title = "".join(part["plain_text"] for part in title_parts).strip()
    if not title:
        raise RuntimeError("The published page has an empty title.")
    publish_date = properties.get("publish date", {}).get("date") or {}
    tags = properties.get("tags", {}).get("multi_select", [])
    front_matter = {
        "title": title,
        "date": publish_date.get("start") or page["created_time"],
        "publishDate": page["created_time"],
        "tags": [tag["name"] for tag in tags],
    }
    document = notion_request(token, f"pages/{page['id']}/markdown")
    if document.get("truncated") or document.get("unknown_block_ids"):
        raise RuntimeError("Notion returned incomplete page content.")
    bundle.mkdir()
    cover = page.get("cover")
    if cover:
        cover_url = cover.get(cover.get("type"), {}).get("url")
        if not cover_url:
            raise RuntimeError("The Notion page cover has no download URL.")
        front_matter["featureimage"] = download_image(cover_url, bundle, "feature")
        front_matter["showHero"] = True
    markdown = replace_images(document["markdown"], bundle)
    header = json.dumps(front_matter, ensure_ascii=False, indent=2)
    (bundle / "index.md").write_text(f"{header}\n\n{markdown.strip()}\n", encoding="utf-8")
    print(f"Prepared {bundle.name}: date {front_matter['date']}, publishDate {front_matter['publishDate']}.")


def main():
    parser = argparse.ArgumentParser(description="Import published Notion pages as Hugo posts.")
    parser.add_argument("posts_dir", type=Path, help="Existing Hugo content/posts directory")
    args = parser.parse_args()
    token = os.environ.get("NOTION_TOKEN", "").strip()
    source_id = os.environ.get("NOTION_DATA_SOURCE_ID", "").strip()
    if not token or not source_id:
        parser.error("Set NOTION_TOKEN and NOTION_DATA_SOURCE_ID before importing.")
    try:
        source_id = str(UUID(source_id))
    except ValueError:
        parser.error("NOTION_DATA_SOURCE_ID must be a Notion data source ID.")
    if not args.posts_dir.is_dir():
        parser.error(f"Hugo posts directory does not exist: {args.posts_dir}")

    with tempfile.TemporaryDirectory(prefix=".notion-", dir=args.posts_dir.parent) as staging:
        pending = {}
        for page in published_pages(token, source_id):
            name = f"notion-{UUID(page['id']).hex}"
            destination = args.posts_dir / name
            if destination.exists() or destination.is_symlink() or name in pending:
                raise RuntimeError(f"Duplicate Hugo post path: {destination}")
            bundle = Path(staging) / name
            try:
                write_post(token, page, bundle)
            except (RuntimeError, KeyError) as error:
                raise RuntimeError(f"Notion page {page['id']}: {error}") from None
            pending[name] = bundle
        for name, bundle in pending.items():
            bundle.rename(args.posts_dir / name)
    print(f"Imported {len(pending)} published Notion post(s).")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f"Notion sync failed: {error}")
