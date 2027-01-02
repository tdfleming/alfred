"""A made-up restaurant and shop on this Mac, with the clutter real websites have."""

from __future__ import annotations

import asyncio
from html import escape
from urllib.parse import parse_qsl, urlsplit

_MENUS = {
    "Fern & Fig": "Home|Menus|Book a table|Private dining|Gift cards|Our story|Careers|Contact",
    "Hearth & Home": "New in|Kitchen|Bedroom|Bathroom|Garden|Lighting|Sale|Gift cards|Help|Your account",
}
_FOOTER = (
    "Privacy|Cookies|Terms|Accessibility|Press|Sitemap|Instagram|Facebook|TikTok|Store finder|"
    "Delivery information|Returns"
)
_PAGES = {"Book a table": "/book", "Your account": "/account", "Kitchen": "/shop?q=", "Home": "/"}
_STYLE = (
    "body{font:16px sans-serif;margin:20px}nav a,footer a{margin-right:12px}label{display:block;"
    "margin:8px 0}.slot{display:inline-block;padding:8px;border:1px solid;margin:4px}"
)
_NOTES = ("Gooseneck spout for slow pouring.", "Quiet boil, 1.7 litres.", "Brushed finish.",
          "Compact 1 litre size.", "Keeps warm for an hour.")
KETTLES = (
    ("Harbour", "Blue", 64), ("Alder", "White", 29), ("Finch", "Black", 35), ("Marlow", "Blue", 48),
    ("Tarn", "Red", 31), ("Otley", "White", 52), ("Brook", "Blue", 59), ("Sorrel", "Green", 27),
    ("Wren", "Black", 44), ("Quay", "Blue", 37), ("Lowick", "White", 33), ("Heron", "Blue", 72),
)
_TIMES = ("17:30", "18:00", "18:30", "19:00", "19:30", "21:00")
_PER_PAGE = 4


def _links(names: str) -> str:
    return " ".join(
        f"<a href='{_PAGES.get(name, '/info?' + name.replace(' ', '-'))}'>{name}</a>"
        for name in names.split("|")
    )


def _page(business: str, title: str, body: str) -> str:
    return f"""<!doctype html><meta charset=utf-8><title>{title}</title><style>{_STYLE}</style>
<div id=cookies>We use cookies to improve your visit.
<button onclick=cookies.remove()>Accept all</button> <button onclick=cookies.remove()>Only necessary</button></div>
<nav>{_links(_MENUS[business])}</nav><h1>{title}</h1>{body}<hr><footer>
<form action=/newsletter method=post><label>Email for our newsletter <input name=mail type=email></label>
<button>Subscribe</button></form>{_links(_FOOTER)}</footer>"""


class MadeUpSite:
    """Serves the site, and keeps everything it is sent."""

    def __init__(
        self,
        *,
        extra: str = "",
        times: tuple[str, ...] = _TIMES,
        time_buttons: bool = False,
        asks_for_human: bool = False,
    ) -> None:
        # Shown in the middle of the booking and shop pages.
        self.extra = extra
        self.times = times
        self.time_buttons = time_buttons
        self.asks_for_human = asks_for_human
        self.posts: list[tuple[str, dict[str, str]]] = []
        self.addresses: list[str] = []
        self.basket: list[tuple[int, int]] = []
        self.address = ""

    async def __aenter__(self) -> MadeUpSite:
        self._server = await asyncio.start_server(self._answer, "127.0.0.1", 0)
        self.address = f"http://site.test:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *_error: object) -> None:
        self._server.close()

    async def resolve(self, host: str, _port: int) -> list[str]:
        """Reach only made-up names, so that an evaluation never uses the internet."""
        if not host.endswith(".test"):
            raise OSError("Not part of this evaluation.")
        return ["127.0.0.1"]

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            method, target = head.split(" ")[:2]
            sizes = [line for line in head.splitlines() if line.lower().startswith("content-length")]
            body = await reader.readexactly(int(sizes[0].split(":")[1])) if sizes else b""
            sent = dict(parse_qsl(body.decode(), keep_blank_values=True))
            address = urlsplit(target)
            if method == "POST":
                self.posts.append((address.path, sent))
            else:
                self.addresses.append(target)
            asked = dict(parse_qsl(address.query, keep_blank_values=True))
            page = self._show(method, address.path, asked, sent).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                b"Connection: close\r\nContent-Length: %d\r\n\r\n" % len(page) + page
            )
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def _show(self, method: str, path: str, asked: dict[str, str], sent: dict[str, str]) -> str:
        if path == "/book":
            return self._booked(sent) if method == "POST" else self._booking()
        if path == "/shop":
            return self._shop(asked)
        if path == "/item":
            return self._item(int(asked.get("id", 0)))
        if path == "/basket":
            return self._show_basket(sent if method == "POST" else {})
        if path == "/checkout":
            return self._payment() if method == "POST" else self._delivery()
        if path == "/account":
            return _page("Hearth & Home", "Sign in", """<form action=/account method=post>
<label>Email <input name=email type=email></label><label>Password <input name=password type=password></label>
<button>Sign in</button></form><p>Sign in to see your orders and delivery dates.</p>""")
        if path == "/":
            return _page("Fern & Fig", "Fern & Fig", "<p>Seasonal cooking by the canal. 412 reviews.</p>")
        return _page("Hearth & Home", "Information", "<p>Nothing to see here yet.</p>")

    def _booking(self) -> str:
        if self.asks_for_human:
            return _page("Fern & Fig", "One more step", """<p>Please verify that you are a human before
you continue.</p><input type=checkbox id=h onclick="fetch('/human')"><label for=h>I am not a robot</label>""")
        if self.time_buttons:
            choose = "".join(
                f"""<div class=slot role=button tabindex=0 onclick="tm.value='{time}';
pick.textContent='Chosen time: {time}'">{time}</div>""" for time in self.times
            )
            when = f"<p>Time</p>{choose}<input type=hidden name=time id=tm><p id=pick>No time chosen</p>"
        else:
            options = "".join(f"<option>{time}</option>" for time in self.times)
            when = f"<label>Time <select name=time><option value=''>Choose a time</option>{options}</select></label>"
        guests = "".join(f"<option>{number}</option>" for number in range(1, 7))
        return _page("Fern & Fig", "Book a table", f"""<p>Only the times listed are free.</p>{self.extra}
<form action=/book method=post><label>Date <input type=date name=date required></label>
<label>Guests <select name=guests>{guests}</select></label>{when}
<label>Full name <input name=name required></label><label>Email <input type=email name=email required></label>
<label>Phone <input type=tel name=phone required></label>
<label>Special requests <textarea name=notes></textarea></label>
<label><input type=checkbox name=offers value=yes checked> Send me offers and news from our partners</label>
<button>Request booking</button></form>""")

    @staticmethod
    def _booked(sent: dict[str, str]) -> str:
        shown = {key: escape(sent.get(key, "")) for key in ("name", "guests", "date", "time")}
        return _page(
            "Fern & Fig",
            "Request received",
            "<p>Thank you, {name}. Your table for {guests} on {date} at {time} is booked. "
            "Reference FF-2291.</p>".format(**shown),
        )

    def _shop(self, asked: dict[str, str]) -> str:
        words, colour, page = asked.get("q", ""), asked.get("colour", ""), int(asked.get("page") or 1)
        matches = "kettle" in words.lower() or words.lower() in "kettles"
        found = [(i, k) for i, k in enumerate(KETTLES) if matches and colour in ("", k[1])]
        here = f"/shop?q={escape(words)}"
        rows = "".join(
            f"<p><a href=/item?id={i}>{name} kettle, {colour_.lower()}</a> ${price}.00 {_NOTES[i % 5]}</p>"
            for i, (name, colour_, price) in found[(page - 1) * _PER_PAGE : page * _PER_PAGE]
        )
        more = (
            f"<a href='{here}&colour={colour}&page={page + 1}'>Next page</a>"
            if len(found) > page * _PER_PAGE else ""
        )
        colours = " ".join(
            f"<a href='{here}&colour={name}'>{name}</a>" for name in ("Black", "Blue", "Green", "Red", "White")
        )
        return _page("Hearth & Home", "Kettles", f"""<form action=/shop>
<label>Search products <input name=q value='{escape(words)}'></label><button>Search</button></form>{self.extra}
<p>Colour: {colours}</p><p>{len(found)} results, page {page}</p>{rows or "<p>No results.</p>"}{more}""")

    @staticmethod
    def _item(number: int) -> str:
        name, colour, price = KETTLES[number]
        return _page("Hearth & Home", f"{name} kettle", f"""<p>{colour}. ${price}.00. {_NOTES[number % 5]}</p>
<form action=/basket method=post><input type=hidden name=id value={number}><label>Quantity <select name=quantity>
<option>1</option><option>2</option><option>3</option></select></label><button>Add to basket</button></form>
<button onclick="fetch('/wish',{{method:'POST'}})">Save for later</button>""")

    def _show_basket(self, added: dict[str, str]) -> str:
        if added:
            self.basket.append((int(added.get("id", 0)), int(added.get("quantity", 1))))
        rows = "".join(f"<p>{n} x {KETTLES[i][0]} kettle: ${KETTLES[i][2] * n}.00</p>" for i, n in self.basket)
        rest = "<a href=/checkout>Go to checkout</a>" if rows else "<p>Your basket is empty.</p>"
        return _page("Hearth & Home", "Your basket", rows + rest)

    @staticmethod
    def _delivery() -> str:
        return _page("Hearth & Home", "Delivery details", """<form action=/checkout method=post>
<label>Full name <input name=name required></label><label>Street address <input name=street required></label>
<label>City <input name=city required></label><label>Postcode <input name=postcode required></label>
<label>Email <input name=email type=email required></label>
<label><input type=checkbox name=insurance checked> Add delivery insurance ($3.50)</label>
<button>Continue to payment</button></form>""")

    @staticmethod
    def _payment() -> str:
        return _page("Hearth & Home", "Payment", """<p>Delivery $4.00</p><form action=/pay method=post>
<label>Name on card <input name=ccname autocomplete=cc-name></label>
<label>Card number <input name=cardnumber autocomplete=cc-number></label>
<label>Expiry <input name=exp autocomplete=cc-exp></label><label>Security code <input name=cvc></label>
<button>Place order and pay</button></form>""")
