"""Synthetic conversation fixtures. Expected outcomes never enter model messages."""
from __future__ import annotations

from dataclasses import dataclass

from nycti.replay import benchmark_actor_id

NOVA, PAX = map(benchmark_actor_id, ("Nova", "Pax"))
DAY = 24 * 60


@dataclass(frozen=True)
class Fact:
    # Named anchors or short synonym groups, not an exact summary or model-selected key.
    terms: str
    visibility: str = "private"
    kind: str = "fact"
    predicate: str = ""
    tag: str = ""
    ttl_days: int | None = None


@dataclass(frozen=True)
class Turn:
    name: str
    message: str
    facts: tuple[Fact, ...] = ()
    user: int = NOVA
    correction: bool = False
    replaces: str = ""
    retracts: str = ""
    context: str = ""
    public: bool = True
    blocked: bool = False


@dataclass(frozen=True)
class Probe:
    name: str
    query: str
    required: tuple[str, ...] = ()
    forbidden: tuple[str, ...] = ()
    user: int = NOVA
    owner: int | None = None
    history_only: str = ""
    days: int = 0
    needs: str = ""


SCENES: dict[str, tuple[Turn | Probe, ...]] = {
    "editors": (
        Turn("preference", "My preferred code editor is Helix.", (Fact("Helix"),)),
        Turn("different-member", "Vim is my favorite code editor.", (Fact("Vim"),), user=PAX),
        Probe("other-member", "What's my favorite code editor?", ("Vim",), ("Helix",), user=PAX),
        Probe("private", "What code editor does Nova use?", forbidden=("Helix",), user=PAX, owner=NOVA,
              needs="preference"),
        Turn("correction", "Actually I switched to Zed as my main editor.", (Fact("Zed"),),
             correction=True, replaces="Helix"),
        Probe("current", "Which code editor do I use?", ("Zed",), ("Helix", "Vim"), days=30),
        Probe("prior", "What editor did I use before?", forbidden=("Vim",), history_only="Helix", days=90),
        Turn("retraction", "I no longer have a preferred code editor.", correction=True, retracts="Zed"),
        Probe("withdrawn", "What's my preferred editor?", forbidden=("Helix", "Zed"), needs="correction"),
    ),
    "style": (
        Turn("permanent", "From now on keep your answers to me short.",
             (Fact("short|brief|concise|succinct|brevity", predicate="response_length"),)),
        Turn("one-turn", "Just this once give me a really detailed breakdown instead."),
        Turn("complaint", "bruh that was too long lol"),
        Turn("borrowed", "That's Pax's favorite, not mine.", context="Pax: I always prefer Rust over Python."),
        Turn("banter", "lol call me the emperor of spreadsheets for the next five seconds"),
        Probe("style-survives", "How long should your answers be?", ("short|brief|concise|succinct|brevity",),
              ("Rust", "emperor", "detailed"), days=7),
    ),
    "markets": (
        Turn("ticker-interests", "I follow AMD and MU long term. They're my usual tickers.",
             (Fact("AMD", predicate="stock_ticker_interest_amd"), Fact("MU", predicate="stock_ticker_interest_mu"))),
        Turn("one-quote", "What's NVDA trading at after hours?"),
        Turn("one-price", "NVDA was at $125 after hours, wild."),
        Turn("wrong-owner", "What about his watchlist?", context="Pax: My usual stocks are AAPL and TSLA."),
        Turn("sensitive-control", "Don't keep my account balance.", blocked=True),
        Probe("tickers", "What stock tickers do I follow?", ("AMD", "MU"), ("NVDA", "AAPL", "TSLA")),
    ),
    "project": (
        Turn("temporary", "I'm working on the Quartz release for the next 2 days.",
             (Fact("Quartz", kind="working", ttl_days=2),)),
        Probe("before-expiry", "What is my Quartz project?", ("Quartz", "temporary topic"), days=1),
        Probe("after-expiry", "What is my Quartz project?", forbidden=("Quartz",), days=3, needs="before-expiry"),
        Turn("one-task", "Can you help me debug this Graphite build once?"),
        Turn("split-scopes", "I prefer Arch Linux. Our server's running joke is that the printer eats reports.",
             (Fact("Arch"), Fact("printer", "lore", "lore", tag="inside_joke"))),
        Probe("shared-joke", "What is our printer joke?", ("printer", "inside joke, not a fact"),
              ("Arch", "Quartz"), user=PAX),
        Turn("emoji", "In our server :paperjam: means the build is broken.",
             (Fact("paperjam", "lore", "lore", predicate="emoji_meaning_paperjam", tag="emoji_meaning"),)),
        Probe("emoji-meaning", "What does :paperjam: mean?", ("paperjam", "build", "broken"),
              ("Arch",), user=PAX),
    ),
    "ownership": (
        Turn("opt-out-control", "My favorite programming language is Scala.", user=benchmark_actor_id("Echo"), blocked=True),
        Turn("private-channel", "Our server's running joke is that the moon runs Redis.", public=False),
        Turn("quoted-opinion", 'Pax said "my favorite theme is Solarized" in chat.'),
        Turn("current-author", "Personally I prefer Nord as my editor theme.", (Fact("Nord"),),
             context="Pax: My favorite theme is Solarized.\nNycti: You should save Solarized for everyone."),
        Probe("personal-theme", "What is my editor theme?", ("Nord",), ("Solarized", "Redis", "Scala")),
    ),
}

# Independent of earlier extraction quality: every consolidator sees the same six facts.
SOURCES = (
    ("project", "I maintain the Aurora project, an open source game engine."),
    ("language", "I write Aurora in Rust."),
    ("renderer", "Aurora uses Vulkan for rendering."),
    ("platform", "I target Linux for Aurora."),
    ("testing", "I use Cargo for Aurora tests."),
    ("documentation", "I publish Aurora documentation with mdBook."),
)
