"""Which pictures are opened, for an article's copy and for the edition: the listed formats, up to
the pixel limit. Every picture is made here."""

import io
import json
import struct
import zlib

import pytest
from briefing import copies, edition, reader
from briefing.feeds import Page
from PIL import Image, ImageFile, features

from . import data
from .test_feed_limits import SITE

SIDE = 256
WORDS = "An invented sentence about an invented network with nothing in it to act on. " * 8


def noise() -> Image.Image:
    return Image.effect_noise((SIDE, SIDE), 60).convert("RGB")


def saved(img: Image.Image, kind: str, **options) -> bytes:
    out = io.BytesIO()
    img.save(out, kind, **options)
    return out.getvalue()


def picture(kind: str) -> bytes:
    """An invented picture in the format of this name."""
    if kind == "MPO":  # what some cameras write: a JPEG with a second one behind it
        return saved(noise(), kind, save_all=True, append_images=[noise()])
    if kind == "BLP":
        return saved(noise().convert("P"), kind)
    if kind == "ICNS":  # one part, a PNG
        part = saved(noise(), "PNG")
        sizes = [struct.pack(">I", len(part) + n) for n in (16, 8)]
        return b"icns" + sizes[0] + b"ic08" + sizes[1] + part
    if kind == "FITS":  # Pillow reads these and does not write them
        cards = [("SIMPLE", "T"), ("BITPIX", 8), ("NAXIS", 2), ("NAXIS1", SIDE), ("NAXIS2", SIDE)]
        lines = [f"{name:<8}= {value:>20}".ljust(80) for name, value in cards]
        return "".join([*lines, "END"]).ljust(2880).encode() + noise().convert("L").tobytes()
    return saved(noise(), kind)


def declared(wide: int, tall: int) -> bytes:
    """A PNG of a few bytes whose header gives this size."""

    def chunk(name: bytes, body: bytes) -> bytes:
        check = struct.pack(">I", zlib.crc32(name + body))
        return struct.pack(">I", len(body)) + name + body + check

    header = struct.pack(">IIBBBBB", wide, tall, 8, 0, 0, 0, 0)
    parts = [(b"IHDR", header), (b"IDAT", zlib.compress(b"\0")), (b"IEND", b"")]
    return b"\x89PNG\r\n\x1a\n" + b"".join(chunk(name, body) for name, body in parts)


@pytest.fixture
def copied(db):
    """The pictures an article's copy keeps when the one it names is these bytes."""
    item_id = data.items(db, data.source(db), data.entries(1))[0]

    def made(raw):
        block = {"type": "image", "url": "https://news.example/a", "alt": "", "caption": ""}
        db.run("DELETE FROM article_copies")
        copies.keep(db, item_id, Page.of(WORDS, blocks=[block]), False, None)
        copies.pictures(db, item_id, lambda _url: raw)
        return db.all("SELECT jpeg FROM article_pictures")

    return made


@pytest.fixture
def shown(db, monkeypatch):
    """The picture the edition keeps for a pick whose page, or whose Reddit post, gives these
    bytes."""

    def made(raw, by):
        monkeypatch.setattr(edition.feeds, "picture", lambda _links: raw)
        page = Page(WORDS)
        page.image = raw if by == "page" else b""
        item = {
            "id": 1,
            "url": "https://www.reddit.com/r/e/comments/a/x/",
            "title": "T",
            "text": "Body.",
            "source_title": "r/e",
            "picture": "https://preview.example/a" if by == "post" else "",
        }
        model = data.Model(json.dumps({"summary": "Fine."}))
        return edition.summarise(db, model, item, False, lambda _u: page)[2]

    return made


@pytest.fixture
def decoded(monkeypatch):
    """The size of each picture whose pixels were read."""
    sizes = []
    real = ImageFile.ImageFile.load

    def load(self):
        sizes.append(self.size)
        return real(self)

    monkeypatch.setattr(ImageFile.ImageFile, "load", load)
    return sizes


@pytest.mark.parametrize("kind", ["JPEG", "MPO", "PNG", "GIF", "WEBP"])
def test_a_picture_in_a_listed_format_is_kept(copied, shown, kind):
    raw = picture(kind)
    assert Image.open(io.BytesIO(raw)).format == kind
    kept = [r["jpeg"] for r in copied(raw)] + [shown(raw, "page"), shown(raw, "post")]
    assert len(kept) == 3
    for jpeg in kept:
        img = Image.open(io.BytesIO(jpeg))
        assert (img.format, img.size) == ("JPEG", (SIDE, SIDE))


@pytest.mark.parametrize("kind", ["AVIF", "BLP", "BMP", "FITS", "ICNS", "ICO", "PPM", "TIFF"])
def test_a_picture_in_any_other_format_is_left_out(copied, shown, kind):
    if kind == "AVIF" and not features.check("avif"):
        pytest.skip("this Pillow does not write AVIF")
    raw = picture(kind)
    img = Image.open(io.BytesIO(raw))  # Pillow itself does read it
    assert (img.format, img.size) == (kind, (SIDE, SIDE))
    assert copies.opened(raw) is None
    assert not copied(raw)
    assert shown(raw, "page") == b"" and shown(raw, "post") == b""


def test_a_picture_over_the_pixel_limit_is_left_out_and_never_decoded(copied, shown, decoded):
    assert copies.opened(declared(5000, 5000)).size == (5000, 5000)  # the limit itself
    large = Image.new("L", (5001, 5000), 128)
    for raw in (declared(5001, 5000), saved(large, "PNG"), saved(large, "JPEG")):
        with pytest.raises(Image.DecompressionBombError):
            Image.open(io.BytesIO(raw))
        assert copies.opened(raw) is None
        assert not copied(raw)
        assert shown(raw, "page") == b"" and shown(raw, "post") == b""
    assert not decoded
    assert shown(picture("PNG"), "post") and (SIDE, SIDE) in decoded  # one that is kept is


@pytest.mark.parametrize("kind", ["WEBP", "GIF"])
def test_the_limit_applies_before_the_first_canvas_is_made(kind, monkeypatch):
    from PIL import _webp

    raw = picture(kind) if kind == "WEBP" else saved(noise(), kind, disposal=2)
    # Scale both limits down so the ordinary test picture is just over the limit.
    monkeypatch.setattr(copies, "PIXELS_MAX", copies.PIXELS_MAX // 400)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", Image.MAX_IMAGE_PIXELS // 400)
    assert SIDE * SIDE > copies.PIXELS_MAX

    def unexpected(*_args):
        pytest.fail("Expected no canvas for this picture")

    if kind == "WEBP":
        monkeypatch.setattr(_webp, "WebPAnimDecoder", unexpected)
    else:
        monkeypatch.setattr(Image.core, "fill", unexpected)
    assert copies.opened(raw) is None


def test_the_edition_decodes_in_its_turn_and_does_not_wait_for_ever(shown, monkeypatch):
    raw, held = picture("PNG"), []
    real = edition.mail.thumb

    def thumb(*given):
        held.append(copies.DECODING.locked())
        return real(*given)

    monkeypatch.setattr(edition.mail, "thumb", thumb)
    monkeypatch.setattr(edition, "TURN", 0.01)
    with copies.DECODING:  # another picture is being decoded
        assert shown(raw, "page") == b"" and not held
    assert shown(raw, "page")[:2] == b"\xff\xd8" and held == [True]
    monkeypatch.setattr(edition.mail, "thumb", lambda *_a: 1 / 0)
    assert shown(raw, "page") == b""
    assert not copies.DECODING.locked()  # given back after a failure too


@pytest.mark.parametrize("kind", ["AVIF", "large"])
def test_the_next_metadata_picture_is_tried_for_the_pick_and_copy(db, monkeypatch, kind):
    if kind == "AVIF" and not features.check("avif"):
        pytest.skip("this Pillow does not write AVIF")
    first, second = SITE + "preview", SITE + "photo"
    images = {
        first: picture("AVIF") if kind == "AVIF" else declared(5001, 5000),
        second: picture("JPEG"),
    }
    asked = []

    def download(url, **_kw):
        assert not copies.DECODING.locked()
        asked.append(url)
        return data.page(images[url])

    monkeypatch.setattr(edition.feeds.net, "open_public", download)
    html = (
        f'<meta property="og:image" content="{first}">'
        f'<meta name="twitter:image" content="{second}"><article><p>{WORDS}</p></article>'
    )
    page = reader.page(html.encode(), SITE)
    (item_id,) = data.items(db, data.source(db), data.entries(1))
    item = dict(db.one(copies.ITEM, item_id))
    model = data.Model(json.dumps({"summary": "Fine."}))
    jpeg = edition.summarise(db, model, item, False, lambda _u: page)[2]
    assert jpeg.startswith(b"\xff\xd8") and asked == [first, second]
    copies.keep(db, item_id, page, False, None)
    copies.pictures(db, item_id)
    assert asked == [first, second] * 2
    blocks = db.one("SELECT blocks FROM article_copies WHERE item_id = ?", item_id)["blocks"]
    assert json.loads(blocks)[0]["name"] and SITE not in blocks


@pytest.mark.parametrize(
    "first",
    [
        '<source type="image/avif" srcset="/rack?w=1200 1200w">',
        '<source srcset="/rack.avif 1200w">',
    ],
)
def test_a_page_with_several_formats_gives_the_address_of_a_listed_one(first):
    html = (
        f'<p>{WORDS}</p><picture>{first}<source type="image/webp" srcset="/rack.webp 1200w">'
        '<img src="/rack.jpg"></picture>'
    )
    blocks = reader.blocks_of(html, "https://news.example/")
    urls = [b["url"] for b in blocks if b["type"] == "image"]
    assert urls == ["https://news.example/rack.webp"]
