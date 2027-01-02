#!/usr/bin/env python3
"""Refresh today's news sections from public RSS feeds.

This script does the mainstream-news and sports half of a refresh run.
It does not call X; use the X connector and scripts/fetch_x.py for On X.

Feeds listed here were checked with curl from this box on 2026-11-19.
Only feeds that returned a usable RSS or Atom document are included.
ESPN's public RSS (https://www.espn.com/espn/rss/news) returned HTTP 202
with an empty body. The official FOX Sports RSS/API endpoints returned
404 or an invalid-partner-key error. Those are omitted. FOX News Sports,
CBS Sports, Yahoo Sports, BBC Sport, ABC Sports, NPR Sports, and CBS
News Sports are used instead.

Usage:
  python3 scripts/refresh_feeds.py
  python3 scripts/refresh_feeds.py --date 2026-11-19
  python3 scripts/refresh_feeds.py --dry-run

The edition date rolls over at midnight America/New_York. Stories are
kept only when their article URL can be fetched successfully. On X posts
are left untouched. After writing the day file, this script runs
add_day.py so data/index.json stays in sync.
"""

from __future__ import annotations

import argparse
import gzip
import html
from html.parser import HTMLParser
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
ET_ZONE = ZoneInfo("America/New_York")
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_PER_SECTION = 5
MIN_FRESH = 3
# Editor: at most this many stories from one source per section, unless
# the section would otherwise be short.
MAX_PER_SOURCE = 2
# Editor (Nov 21): stories older than this are used only after fresher ones
# (stale ABC/NPR items sat in the slate for every run on Nov 20 and 21).
FRESH_HOURS = 36
# Editor (Nov 23): subject-level diversity. Dave: "too many stories of Jensen
# Huang being out at Nvidia ..he apparently came back today" (9 of 45 slots on
# Nov 23). Stories that share a hot named subject (a name in the headlines of at
# least TOPIC_HOT_MIN distinct candidate stories, e.g. Jensen Huang / Nvidia) are
# capped at TOPIC_MAX_PER_SECTION per section and TOPIC_MAX_PER_EDITION across
# the edition; the freshest one wins and the slot is backfilled.
TOPIC_HOT_MIN = 3
TOPIC_MAX_PER_SECTION = 1
TOPIC_MAX_PER_EDITION = 2
# A subject story this many hours older than the subject's newest story is
# superseded (dropped), as is a departure headline once a return/reversal exists.
SUPERSEDE_HOURS = 24
# Editor (Nov 26): within a section, two stories whose headline + summary lead
# share this many named entities are the same subject even if no single name is
# hot (CBS "Trump claims 'fake economic numbers'..." + ABC "Trump calls the
# pre-election GDP figures 'fake'..." both name GDP / Commerce / Department).
TOPIC_SHARED_ENTITIES = 3
# Editor (Nov 27): within a section, two headlines sharing this many content
# words (any case, digits/scores ignored) are the same subject. CBS ran its
# article "Fake online stores may fool AI shopping bots on Black Friday" and its
# video "AI shopping agents face huge threats on Black Friday" together in AI for
# 25 of 30 runs (shared: ai/shopping/black/friday, all exempt as entities).
# Replayed Nov 18-27: hits were same-subject pairs (Apple AI agent x2, Mynd
# Reader sessions, Miley Cyrus, Hunger Games, Fiona hippo, Seattle ICE).
TOPIC_SHARED_HEADLINE_WORDS = 4

# section -> list of feeds. "prefer" is an optional URL-path substring
# list; if set, items whose URL matches are preferred for that section.
FEEDS: list[dict] = [
    # News
    {"url": "https://feeds.npr.org/1001/rss.xml", "source": "NPR", "section": "news"},
    {"url": "https://www.cbsnews.com/latest/rss/main", "source": "CBS News", "section": "news"},
    {"url": "https://abcnews.go.com/abcnews/topstories", "source": "ABC News", "section": "news"},
    {"url": "https://feeds.bbci.co.uk/news/rss.xml", "source": "BBC News", "section": "news"},
    # Politics
    {"url": "https://feeds.npr.org/1014/rss.xml", "source": "NPR", "section": "politics"},
    {"url": "https://www.cbsnews.com/latest/rss/politics", "source": "CBS News", "section": "politics"},
    {"url": "https://abcnews.go.com/abcnews/politicsheadlines", "source": "ABC News", "section": "politics"},
    # Editor (Nov 26): NBC News politics replaces Politico, whose article pages
    # return a Cloudflare 403 challenge to this box, so no Politico story ever
    # passed link verification (0 appearances Nov 19-26).
    # Only nbcnews.com/politics/ articles (the feed also carries U.S.-news
    # items and TODAY / Meet the Press video clips).
    {"url": "https://feeds.nbcnews.com/nbcnews/public/politics", "source": "NBC News", "section": "politics", "prefer": ["nbcnews.com/politics/"]},
    # Economy
    {"url": "https://feeds.npr.org/1006/rss.xml", "source": "NPR", "section": "economy"},
    {"url": "https://www.cbsnews.com/latest/rss/moneywatch", "source": "CBS News", "section": "economy"},
    {"url": "https://abcnews.go.com/abcnews/businessheadlines", "source": "ABC News", "section": "economy"},
    {"url": "https://www.cnbc.com/id/100003114/device/rss/rss.html", "source": "CNBC", "section": "economy"},
    # Sports (ESPN and official FOX Sports/FS1 RSS did not work from this box)
    # Editor (Dec 15): FOX News Sports dropped (0 fresh items Dec 14 and Dec 15).
    {"url": "https://www.cbssports.com/rss/headlines/", "source": "CBS Sports", "section": "sports"},
    {"url": "https://sports.yahoo.com/rss/", "source": "Yahoo Sports", "section": "sports"},
    {"url": "https://abcnews.go.com/abcnews/sportsheadlines", "source": "ABC News", "section": "sports"},
    # Editor (Dec 23): NPR 1008 is "NPR Topics: Culture" (sent Wild Card poet interview
    # into Sports for 26 runs Dec 22-23); 1055 is "NPR Topics: Sports".
    {"url": "https://feeds.npr.org/1055/rss.xml", "source": "NPR", "section": "sports"},
    # Editor (Dec 14): CBS News sports dropped (0 fresh items Sun Dec 13 and Mon Dec 14; newest Sat 7:55 PM).
    # Editor (Dec 7): BBC Sport's feed also carries a few bbc.co.uk/news/ and iPlayer
    # items ("I'm A Celebrity winner crowned ... featuring Rooney" held Sports 6 runs).
    # Prefer /sport/ articles (falls back to all items only if fewer than 2 match).
    {"url": "https://feeds.bbci.co.uk/sport/rss.xml", "source": "BBC Sport", "section": "sports", "prefer": ["/sport/"]},
    # Movies
    {"url": "https://feeds.npr.org/1045/rss.xml", "source": "NPR", "section": "movies"},
    # Editor (Dec 31): Variety's main feed had only 2 usable movie items;
    # its film-category feed had 8 usable /film/ items, like TV's dedicated feed.
    {
        "url": "https://variety.com/v/film/feed/",
        "source": "Variety",
        "section": "movies",
        "prefer": ["/film/", "/movies/"],
    },
    # Editor (Nov 24): THR's main feed had <2 /movies/ items, so the fallback put
    # a TV interview and a Broadway labor story in Movies; use the movies-category
    # feed (10/10 movie items, all fresh), like TV's /c/tv/feed/.
    {
        "url": "https://www.hollywoodreporter.com/c/movies/feed/",
        "source": "The Hollywood Reporter",
        "section": "movies",
        "prefer": ["/movies/", "/film/"],
    },
    # Editor (Jan 1, 2027): Movies had only 8 distinct stories on New Year's Day;
    # add Deadline's film-category feed as a fourth movie source.
    {"url": "https://deadline.com/v/film/feed/", "source": "Deadline", "section": "movies"},
    # TV
    # Editor (Nov 20): Deadline's main feed URLs carry no section path, so the
    # old "prefer" never matched and non-TV items (e.g. court news) leaked in.
    # Its TV-category feed is already TV-only.
    {"url": "https://deadline.com/v/tv/feed/", "source": "Deadline", "section": "tv"},
    # Editor (Nov 22): Variety's main feed had <2 /tv/ items, so the fallback
    # put music and film stories (Don Toliver concert, Avengers casting) in TV.
    # Use Variety's TV-category feed.
    {
        "url": "https://variety.com/v/tv/feed/",
        "source": "Variety",
        "section": "tv",
        "prefer": ["/tv/"],
    },
    # Editor (Nov 22): ABC entertainment is general entertainment (its "prefer"
    # paths match everything): stale "Josephine" all day Nov 20-21, then a box-
    # office story and a music wedding in TV on Nov 22. THR's TV feed replaces it.
    {
        "url": "https://www.hollywoodreporter.com/c/tv/feed/",
        "source": "The Hollywood Reporter",
        "section": "tv",
    },
    # Editor (Dec 23): 4th TV feed after TV fell to 4 stories across 4 Sunday midday
    # runs on Dec 20. IndieWire TV is trade-quality (12/12 usable, 4/4 verified).
    {"url": "https://www.indiewire.com/t/tv/feed/", "source": "IndieWire", "section": "tv"},
    # Media
    # Editor (Nov 20): Media = the media business. THR's business feed replaces
    # Deadline's unfiltered main feed.
    # Editor (Nov 21): Variety's main feed had no /biz/ items on the weekend, so
    # the "prefer" fallback filled Media with film interviews; use Variety's
    # business-category feed instead. CBS entertainment (book excerpts, Saturday
    # Sessions music videos) is replaced by Deadline's business-category feed.
    {
        "url": "https://www.hollywoodreporter.com/c/business/feed/",
        "source": "The Hollywood Reporter",
        "section": "media",
    },
    {"url": "https://variety.com/v/biz/feed/", "source": "Variety", "section": "media"},
    {"url": "https://deadline.com/v/business/feed/", "source": "Deadline", "section": "media"},
    # Editor (Dec 13): the three trade business feeds go quiet on weekends (0
    # fresh items Sat+Sun Dec 12-13; Media showed the same 5 stories for 57
    # straight runs). Semafor's all-desk feed carries its Media desk (published
    # mostly Sun/Mon); only items whose RSS category is exactly "Media" are used.
    {"url": "https://www.semafor.com/rss.xml", "source": "Semafor", "section": "media", "category": "Media"},
    # Music
    {"url": "https://feeds.npr.org/1039/rss.xml", "source": "NPR", "section": "music"},
    {"url": "https://www.billboard.com/feed/", "source": "Billboard", "section": "music"},
    {"url": "https://pitchfork.com/feed/feed-news/rss", "source": "Pitchfork", "section": "music"},
    {"url": "https://www.rollingstone.com/music/music-news/feed/", "source": "Rolling Stone", "section": "music"},
    # AI / tech (filtered to AI-related items in collect_section)
    {"url": "https://techcrunch.com/feed/", "source": "TechCrunch", "section": "ai", "ai_only": True},
    {"url": "https://www.theverge.com/rss/index.xml", "source": "The Verge", "section": "ai", "ai_only": True},
    {"url": "https://www.wired.com/feed/rss", "source": "Wired", "section": "ai", "ai_only": True},
    {"url": "https://www.cbsnews.com/latest/rss/technology", "source": "CBS News", "section": "ai", "ai_only": True},
    {"url": "https://abcnews.go.com/abcnews/technologyheadlines", "source": "ABC News", "section": "ai", "ai_only": True},
    {"url": "https://feeds.npr.org/1019/rss.xml", "source": "NPR", "section": "ai", "ai_only": True},
]

SECTION_TITLES = {
    "ai": "AI",
    "news": "News",
    "x": "On X",
    "politics": "Politics",
    "economy": "Economy",
    "sports": "Sports",
    "movies": "Movies",
    "tv": "TV",
    "media": "Media",
    "music": "Music",
}
SECTION_ORDER = list(SECTION_TITLES)
STORY_SECTIONS = [s for s in SECTION_ORDER if s != "x"]

AI_RE = re.compile(
    r"\b(ai|a\.i\.|artificial intelligence|machine learning|openai|anthropic|"
    r"chatgpt|claude|gemini|deepseek|llm|large language|xai|gpt-?4|gpt-?5|"
    r"copilot|midjourney|stable diffusion|neural net|generative)\b",
    re.I,
)
# Sports stays national: Philly teams are fine, but skip local Philadelphia-area outlets (Dave, Nov 20, 2026).
LOCAL_OUTLET_RE = re.compile(
    r"(inquirer\.com|phillyvoice\.com|nbcphiladelphia\.com|6abc\.com|fox29\.com|cbsnews\.com/philadelphia|"
    r"phillymag\.com|billypenn\.com|whyy\.org|audacy\.com/kyw|audacy\.com/941wip|crossingbroad\.com|"
    r"phillysportsnetwork\.com|nbcsportsphiladelphia\.com|delcotimes\.com|dailylocal\.com|"
    r"Philadelphia Inquirer|PhillyVoice|NBC10|6abc|FOX 29|KYW|94WIP|Crossing Broad|Philly Sports Network)",
    re.I,
)
# Editor: shopping/deal roundups are not news.
# Editor (Nov 21): Variety "Strictly Business" sponsored tax/charity pieces.
# Editor (Nov 23): sportsbook guides and promo posts live under /betting/ (CBS Sports).
# Editor (Nov 23, night): NPR "Up First" newsletter digests (several topics in one
# headline) held a Politics slot 31 of 33 runs and duplicated the House story.
# Editor (Nov 27): Deadline's year-long "2026 Deaths Photo Gallery" (evergreen)
# held a Media slot.
# Editor (Nov 24): Variety ran a BOTOX(R) ad ("Medication Guide, Boxed Warning")
# in Media for 14 runs; Billboard's evergreen "Music Industry Events Calendar".
# Editor (Dec 16): BBC iPlayer/Sounds programme links and BBC display-ad promos
# ("First look: A fairy-tale comedy ..." trailer with a Christmas Day pubDate held
# News all 28 runs on Dec 16; earlier: "Match of the Day", "Listen: The Monday
# Night Club" live streams). History since Oct 1: 7 hits in 9,578 URLs, all promos.
JUNK_URL_RE = re.compile(r"bbc\.co\.uk/(iplayer|sounds)/|at_medium=display_ad|/product-recommendations/|/shopping/|/gift-guide|-strictly-\d+/?$|/betting/|/up-first-newsletter|/biz/lifestyle/|events-calendar|/gallery/[^/]*(deaths|obituar|in-memoriam)|subscription-deal-offer", re.I)
JUNK_HEAD_RE = re.compile(
    # Editor (Nov 26): only Black Friday / Cyber Monday DEAL posts, not retail news
    # ("Necessities join gifts in Black Friday shopping carts", scam warnings).
    r"(black friday|cyber monday)\b.*\b(deals?|sales?|discounts?|off|savings|doorbusters?|picks)\b|"
    r"\b(deals?|sales?|discounts?|percent off|savings)\b.*\b(black friday|cyber monday)|\bup to \d+% off|coupons?\b|discount codes?|what stores are open|store hours|what's open (and closed )?on|what['’]s open and closed|which (retailers|stores|shops) are open (and|or) closed|"
    r"gift guide|prime day|promo code|bonus code|"
    r"bonus(es)? (from|at|with) (betting|sportsbook)|"  # Editor (Nov 21)
    r"\b(best|top)\s+([\w-]+\s+){0,2}deals?\s+(on|for|at)\b|\bstreaming deals?\b|"  # Editor (Dec 18): affiliate/streaming deal roundups ("The Best Streaming Deals on Sling TV...")
    r"\bholiday deals? gets you\b|\bgets you unlimited access\b|"  # Editor (Dec 24): consumer subscription deal promos ("Nugs $100 Holiday Deal Gets You Unlimited Access...")
    r"^\d{1,2}/\d{1,2}(/\d{2,4})?: (CBS|Face the Nation|The Takeout)",  # Editor (Nov 26, Dec 18): full-episode videos ("11/26: CBS Evening News", "12/18: The Takeout with Major Garrett")
    re.I,
)
# Editor (Nov 23): Sports only — sportsbook / betting-app guides and promos
# ("Arkansas Sports Betting 2026: Best Legal AR Sportsbooks & Betting Apps").
# Sports-only so real news about betting laws can still run in News/Politics.
SPORTS_BETTING_RE = re.compile(
    r"sportsbooks?|sports ?betting|betting (apps?|guides?|sites?|promos?|bonus(es)?|offers?|lines?|tips?)|"
    r"legal (online )?(sports )?betting|best bets?|bonus bets?|odds boosts?|\bpromos?\b|parlays?|"
    r"draftkings|fanduel|kalshi|prizepicks|betmgm|caesars sportsbook|fanatics sportsbook|underdog fantasy",
    re.I,
)
# Editor (Nov 22): BBC "The Papers" press review and CBS "Sunday Morning" promo posts.
# Editor (Dec 2): ABC's 24/7 livestream placeholder ("LIVE: ABC News Live", /video/41463246/)
# held a News slot 2 runs today, 11 runs since Nov 15.
# Editor (Dec 3): CBS MoneyWatch monthly rate listicles ("Best CD rates of
# December 2026", "High-yield savings accounts: Best rates and top picks of ...")
# are evergreen service pieces, not news.
JUNK_NEWS_RE = re.compile(r"^the papers:|^this week on .?sunday morning|^live: abc news live\b"
                          r"|^best (cd|savings|money market) rates\b|^high-yield savings accounts:", re.I)
# Editor (Dec 4): NBA/NHL/NFL nicknames — pro games are exempt from the multi-word
# possessive small-college template below ("LeBron James' 30 points lift Lakers past ...").
PRO_NICKNAMES = (
    "Hawks|Celtics|Nets|Hornets|Bulls|Cavaliers|Cavs|Mavericks|Mavs|Nuggets|Pistons|Warriors|Rockets|Pacers|"
    "Clippers|Lakers|Grizzlies|Heat|Bucks|Timberwolves|Wolves|Pelicans|Knicks|Thunder|Magic|76ers|Sixers|Suns|"
    "Trail Blazers|Blazers|Kings|Spurs|Raptors|Jazz|Wizards|"
    "Ducks|Bruins|Sabres|Flames|Hurricanes|Blackhawks|Avalanche|Blue Jackets|Stars|Red Wings|Oilers|Panthers|"
    "Wild|Canadiens|Predators|Devils|Islanders|Rangers|Senators|Flyers|Penguins|Sharks|Kraken|Blues|Lightning|"
    "Maple Leafs|Mammoth|Canucks|Golden Knights|Capitals|Jets|"
    "Cardinals|Falcons|Ravens|Bills|Bears|Bengals|Browns|Cowboys|Broncos|Lions|Packers|Texans|Colts|Jaguars|"
    "Chiefs|Raiders|Chargers|Rams|Dolphins|Vikings|Patriots|Saints|Giants|Eagles|Steelers|49ers|Seahawks|"
    "Buccaneers|Bucs|Titans|Commanders"
)
# Editor (Nov 22): Sports — AP automated small-college score templates
# ("Lipscomb secures 92-67 win over Milligan", "George Mason defeats South
# Florida 73-62") and betting odds/picks posts. Not a team filter.
SPORTS_TEMPLATE_RE = re.compile(
    r"\b(secures|earns) (an? )?\d+-\d+ (win|victory) (over|against)\b|\bdefeats [^,]+ \d+-\d+$|"
    # Editor (Dec 11): also "Campbell scores 17 off the bench, Liberty downs Kentucky Christian 118-47".
    r"^[^,]+ (scores|puts up|has|posts|totals) \d+( off (the )?bench)?, [^,]+ \d+-\d+$|"
    # Editor (Dec 17): unranked/non-pro OT endings for defeats / "scores N, ..." ("Anderson scores 18,
    # UL Monroe defeats Louisiana 58-56 in OT" 11 runs, "Oral Roberts defeats Louisiana 68-67 in OT") and
    # "Catchings scores 24, leads finishing run to give Georgia 90-71 win over West Georgia" (7 runs).
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)(?:.*\bdefeats [^,]+ \d+-\d+|[^,]+ (scores|puts up|has|posts|totals) \d+( off (the )?bench)?, [^,]+ \d+-\d+) in (OT|overtime|2OT|3OT|double overtime|triple overtime)$|"
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+ (scores|puts up|has|posts|totals) \d+, leads [^,]+ \d+-\d+ (win|victory) over [^,]+$|"
    r"^[^,\s]+[’']s? \d+ (help|helps|lead|leads|lift|lifts|power|powers|carry|carries) [^,]+ \d+-\d+$|"
    # Editor (Nov 23): AP small-college "Name scores 28 to help Utah Valley hold off ..." template.
    r"^[^,]+ (scores|puts up|posts|totals|has) \d+ (points )?to (help|lead|lift|power|carry) |"
    # Editor (Nov 25): AP small-college "Name scores 27 in Utah Tech's 124-54 win against
    # Bethesda (CA)" / "Name scores 20 as Cleveland State beats Case Western 76-46"
    # (7 seen Nov 15-25, none with a ranked team). Ranked ("No. 16") games still pass.
    r"^(?!.*\bNo\. \d)[^,]+ (scores|puts up|posts|totals|has) \d+ (points )?(in|as) [^,]+ \d+-\d+|"
    # Editor (Nov 26): AP small-college "Montana State takes down Northwest Indian 110-43"
    # (20 runs on Nov 26) / "Odih scores 15 off the bench, Fordham knocks off Mercy 104-56".
    # Headline must end on the score; ranked games still pass.
    # Editor (Nov 28): plural subject too ("Hilman and San Francisco take down
    # Bethune-Cookman 75-74", "Au-Duke and St. Bonaventure knock off Belmont 71-68").
    r"^(?!.*\bNo\. \d)(?:[^,]+, )?[^,]+ (takes? down|knocks? off) [^,]+ \d+-\d+$|"
    # Editor (Dec 1): "West Virginia wins 87-46 against Mercyhurst" (AP template) and
    # games against non-Division I opponents ("... victory over NAIA's Peru State",
    # "Ball State thumps D-III's Spalding 94-36"). Ranked games still pass the first.
    r"^(?!.*\bNo\. \d)[^,]+ wins \d+-\d+ (against|over) [^,]+$|\b(NAIA|D-II|D-III|Division II|Division III)['’]s\b|"
    # Editor (Dec 2): multi-name variant "Larane, Williams and Boston score 13 apiece as
    # Seattle U beats Norfolk State 89-38" (7 runs). Ranked games still pass.
    r"^(?!.*\bNo\. \d).+ score \d+ (apiece|each) (as|in) [^,]+ \d+-\d+|"
    # Editor (Dec 4): AP small-college variants that slipped through today: plural/OT
    # "Garmendia and Elon secure 78-70 OT win over James Madison" (13 runs) and multi-word
    # possessive "Isaiah Chappell's 24 points help UC Davis defeat North Dakota State
    # 98-95" (17 runs). Replay since Nov 15: 11 hits, all small-college. Ranked games pass.
    r"^(?!.*\bNo\. \d)[^,]+ (secure|earn)s? (an? )?\d+-\d+ (OT |overtime |2OT |double-overtime )?(win|victory) (over|against)\b|"
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+[’']s? \d+ (points )?(help|helps|lead|leads|lift|lifts|power|powers|carry|carries) "
    r"[^,]+ (defeat|beat|past|over|top|edge|rout|down)\w* [^,]+ \d+-\d+$|"
    # Editor (Dec 5): AP "Name scores 18 to guide/propel X to N-N victory over Y" (3 seen
    # since Nov 15, all unranked: Kent State-Toledo, Akron-Ball State, Wichita State-SEMO).
    # Ranked games still pass.
    r"^(?!.*\bNo\. \d)[^,]+ (scores|puts up|posts|totals|has) \d+ (points )?to (guide|propel|push|steer|spark) |"
    # Editor (Dec 4): fan-blog community posts syndicated by Yahoo ("Bernie's Dugout Open
    # Thread: 12/4-12/10", "Game Thread: TCU Football vs. No. 2 Utah Utes"); 5 since Nov 15.
    r"\b(open|game) thread\b|"
    # Editor (Dec 18): Yahoo fan-site uniform-number listicles ("The Greatest Dodgers by Uniform Number: 6-10",
    # "Greatest Rockies Players To Wear Numbers 0-5").
    r"\b(greatest|best)\b.*\b(by (uniform|jersey) number|to wear numbers?)\b|"
    # Editor (Dec 7): plural AP template "Olsen and King score 18 as Auburn defeats Eastern
    # Kentucky 95-60, ..." (17 runs) / "Ndjonga, Daughtry both score 15 to lead Stony Brook
    # to 74-69 victory over Delaware". Ranked and pro-team recaps ("Allen and Mitchell each
    # score 22 as the Cavaliers beat the Bulls ...") still pass.
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b).+ score \d+ (points )?(as|to (help|lead|lift|power|carry|guide|propel)) [^,]+ \d+-\d+|"
    # Editor (Dec 8): AP possessive template ending in overtime: "Lemelman's 30 lead Mercyhurst
    # past Coppin State 89-87 in OT" (13 runs Dec 8), "Moss' 36 lead Appalachian State past
    # Dartmouth 85-84 in OT", "Vanderhorst's 28 lead Iona over Quinnipiac 86-82 in OT" (3 seen
    # since Nov 15, all small-college). Ranked and pro-team games still pass.
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+[’']s? \d+ (points )?(help|helps|lead|leads|lift|lifts|power|powers|carry|carries) "
    r"[^,]+ \d+-\d+ in (OT|overtime|2OT|3OT|double overtime|triple overtime)$|"
    # Editor (Dec 9): more AP small-college variants (replay since Nov 15: all unranked
    # small/mid-major games; pro and ranked recaps still pass):
    # comma pair "Thomas, Hill lead Kennesaw State past Georgia State 75-73" (basketball-size
    # scores only, so football recaps like "Bailey, Gause lead NC State to 28-10 win" pass),
    # possessive "Vice's double-double lifts Kansas State over IU Indianapolis 81-66" (7 runs),
    # stat line "Edmonds has 19 points, 8 rebounds to lead TCU to 88-51 win over Alabama
    # State" (9 runs), and "Georgia Tech ends two-game skid with 71-62 victory over The Citadel".
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+, [^,]+ lead [^,]+ (past|over) [^,]+ "
    r"(?:[4-9]\d|1\d\d)-(?:[4-9]\d|1\d\d)( in [\w -]+)?$|"
    # Editor (Dec 17): also "and" pair ("Tariq Frances and Jamichael Davis lead Rutgers to 85-67 win over Saint Peter's").
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+(?:,| and) [^,]+ lead [^,]+ to (an? )?"
    r"(?:[4-9]\d|1\d\d)-(?:[4-9]\d|1\d\d) (\S+ )?(win|victory) over [^,]+$|"
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+[’']s? ((first|1st) career |season-high |career-high )?(double-double|triple-double) "
    r"(help|helps|lead|leads|lift|lifts|power|powers|carry|carries|sends?) [^,]+ \d+-\d+|"
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+ (has|had|scores|posts|totals) \d+ points, \d+ (rebounds|assists)"
    r"( and \d+ \w+)? (to (lead|help|lift|power|carry|guide|propel)|in|as|and) [^,]+ \d+-\d+|"
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+ (ends|snaps) (a )?[\w-]+-game (skid|losing streak) with (an? )?\d+-\d+ (win|victory) over [^,]+$|"
    r"\bodds\b.*\b(picks?|prediction|best bets?)\b|\b(prediction|picks?)\b.*\bodds\b|"
    # Editor (Dec 9): expert picks/prediction columns without the word "odds" ("Pro Picks:
    # Chiefs will edge the Bengals ..." 4 runs, "Prisco's Week 14 NFL picks: ..." , "Week 14
    # picks, score predictions: ...", "FPL GW12 Scout Picks"). Draft picks / "picks off" pass.
    r"^pro picks:|\bweek \d+ (nfl |college football )?(expert |upset )?picks\b|\bnfl week \d+ (expert |upset )?picks\b|"
    r"\bscore predictions\b|\bour picks for\b|\bscout picks\b|"
    # Editor (Dec 10): AP small-college variants that slipped today: "Cal Baptist never trailed
    # and beat Utah 80-77" (13 runs), "Ben Hammond, Isaiah Elohim each score 17 and Virginia Tech
    # dismantles Maryland Eastern Shore 83-51", "Darius Bivins scores 17 off bench to spark Saint
    # Mary's to 77-73 victory ..."; prediction/odds columns ("Predicting upsets in Week 14 of NFL
    # season", "NFL predictions: ...", "Fury vs Joshua odds: ...") and fan-site "MBB Recap: ...".
    # Ranked and pro-team games still pass.
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+ never trailed (and|as|in) [^,]+ \d+-\d+|"
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b).+ (each |both )?score \d+ (points )?and [^,]+ \d+-\d+$|"
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+ (scores|puts up|posts|totals|has) \d+ (points )?off (the )?bench to (help|lead|lift|power|carry|guide|propel|push|steer|spark) |"
    r"\bpredicting upsets\b|^(nfl|nba|nhl|college football|cfb|week \d+) predictions\b|^[^:]+ vs\.? [^:]+ odds:|^[mw]bb recap:|"
    # Editor (Dec 15): Yahoo fan-site "Recap: OKC Blue have meltdown in 96-92 loss ..." (G League).
    # Editor (Dec 23): also "Instant Recap: Spartans Maul the Grizzlies, 100-57", and unranked/non-pro
    # AP variants with "points and N steals", trailing "at the .../for ...", or "passes N career points".
    r"^(instant )?recap: |"
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+ (scores|puts up|has|posts|totals) \d+( off (the )?bench)?( points)?( and \d+ \w+)?, [^,]+ \d+-\d+( (at |for |on |to ).*)?$|"
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+ (scores|puts up|has|posts|totals) \d+, passes [\d,]+ career points as [^,]+ \d+-\d+|"
    # Editor (Dec 24): unranked/non-pro AP "has N points and N rebounds for X in N-N win over Y"
    # (Arizona State-Idaho, 10 runs Dec 24) and "NFL Picks Week 16: Naughty or Nice".
    r"^(?!.*\bNo\. \d)(?!.*\b(" + PRO_NICKNAMES + r")\b)[^,]+ (?:has|scores?|puts up|posts|totals) \d+ points?(?:,? (?:and )?\d+ (?:rebounds?|assists?|steals?|blocks?))? for [^,]+ in \d+-\d+ (?:win|victory) over\b|"
    r"\b(?:nfl|nba|mlb|nhl|cfb|college football|college basketball) (?:expert |upset )?picks,? week \d+\b|"
    # Editor (Dec 25): matchup prediction columns ("Bills vs. Broncos prediction: ...",
    # "Seahawks vs. Rams prediction: ...") and "bold predictions" roundups (9/9 hits, 0 FP Dec 10-25).
    r"^[^:]+ vs\.? [^:]+ prediction[,:]|\bbold predictions?\b",
    re.I,
)
# Editor (Nov 25): Billboard's "Duran Duran's Biggest Billboard Hits" list took the
# Music slot while the actual news (guitarist Andy Taylor dies, Pitchfork/Rolling
# Stone) was blocked as the same subject. Such lists rank after fresh news.
MUSIC_EVERGREEN_RE = re.compile(
    r"biggest (billboard )?hits|greatest hits:|best songs|essential (songs|albums)|songs? (of all time|to know)",
    re.I,
)
# Editor (Nov 22): TV keeps TV; film/music URLs and box-office stories belong elsewhere.
TV_OFF_RE = re.compile(r"/(film|music|movies)/|box office", re.I)
# Editor (Nov 24): THR's movie feed falls back to TV items; a 'Dancing With the
# Stars' finalist interview (/tv/tv-features/) ran in Movies. Mirror of TV_OFF_RE.
MOVIES_OFF_RE = re.compile(r"\.com/tv/|/(tv|television)/", re.I)
# Editor (Nov 23, night): Sports stays national. Yahoo Sports syndicates local
# papers and TV stations (Spokesman-Review Gonzaga/Eastern Washington items on
# Nov 20, 22 and 23; CT Insider prep football; WPXI). The original outlet is in
# the item's <source>; drop local newspapers and call-sign TV stations. National
# outlets (AP, USA TODAY, NBC Sports, SB Nation, team "Wire" sites) still pass.
LOCAL_ORIGIN_RE = re.compile(
    r",\s*[A-Z][a-z]+\.?$|^(The )?[KW][A-Z]{2,3}\b|Insider$|Spokesman|Times-Union|Enquirer|Gazette|Courier|"
    r"Tribune|Star-Telegram|Register|Dispatch|Herald|Journal|Free Press|Plain Dealer|Oklahoman|Tennessean|"
    r"Commercial Appeal|Deseret|Patriot-News|PennLive|Morning Call|Sentinel|Daily News|Statesman|Advocate|"
    r"Clarion|Citizen|Chronicle|Post-Gazette|Union-Tribune|Times-Picayune|Democrat|"
    # Editor (Dec 1): more Yahoo local origins that slipped through — OregonLive
    # ("Joe Freeman's 3 takeaways from Trail Blazers' win", 19 runs), Cleveland.com,
    # Detroit News, The Bergen Record, Times Record, Baltimore Sun, "Hockey Now" blogs.
    r"OregonLive|Oregonian|Cleveland\.com|MLive|MassLive|\bNJ\.com|\bAL\.com|Syracuse\.com|PennLive|SILive|"
    r"Detroit News|Record$|(?<!The) Sun$|Sun-Times|Hockey Now$",
)
# Editor: Sports stays national; drop high-school / local prep roundups.
# Editor (Nov 28): also the hyphenated URL path. Yahoo Sports' /high-school-sports/
# items (Don Bosco-Bergen Catholic state final, Mesa-Brophy Prep 6A semifinal,
# All-District 1-5A team, a Brazilian Under-14s final) got through on Nov 28.
LOCAL_SPORTS_RE = re.compile(r"\b(high[- ]school|state playoffs?|prep (football|sports|basketball))\b", re.I)
# Editor (Nov 28): Variety files breaking local news under /tv/news/ and /biz/;
# "Strong Earthquake Rattles Los Angeles Area" held a TV slot 8 runs (plus Media 3)
# while News already carried the quake. Disaster news is News, not TV/Media.
ENT_NEWS_OFF_RE = re.compile(r"\b(earthquakes?|aftershocks?)\b", re.I)
# Editor (Nov 30): sponsored / partner bylines in <dc:creator> (Variety "Partner Content").
# Editor (Dec 7): THR tags affiliate/commerce pieces with the category "shopping"
# ("DIRECTV Genre Packs Compared: MyEntertainment vs. MyKids" in TV on Dec 7).
SPONSORED_CATEGORY_RE = re.compile(r"\S Partner$|^(?i:shopping)$")
# Editor (Dec 7): "Where to Watch / How to Stream ..." viewing guides in TV/Movies/Media
# (12 since Nov 15, mostly THR affiliate pieces; "'A Paw Patrol Christmas': When and Where
# to Stream ..." held TV 22 runs, "Where to Watch Texas vs. Georgia SEC Championship Game
# Online" 4). They are service listings, not news.
WATCH_GUIDE_RE = re.compile(r"\b(where|how) to (watch|stream)\b", re.I)
# Editor (Dec 6): Deadline's business feed carries straight politics tagged "Politics"
# (Schumer retirement 9 runs, Waltz press secretary 24 runs on Dec 6; John Wayne forest
# 22 runs Dec 5). In Media such items rank after media-business stories (demoted, not dropped).
MEDIA_DEMOTE_CATEGORY_RE = re.compile(r"^Politics$", re.I)
# Editor (Dec 13): Economy items with no business/economy word in headline or
# summary rank after all on-topic ones (demoted, not dropped). ABC's Business
# wire feed and CBS MoneyWatch carry general news: "Rewriting the rules: How a
# self-published author's novel became a NYT bestseller" (21 runs Dec 13),
# Carney at the G20, UN climate talks, NPR's poetry interview (Dec 12).
NEWS_CLIP_RE = re.compile(r"^watch:", re.I)  # Editor (Dec 14): News video-clip demotion
# Editor (Dec 31): bare "millions" and "strikes" let an iPhone hacking story
# and military news into Economy. Dollar amounts still match via the $ pattern.
ECON_TERMS_RE = re.compile(
    r"\b(econom\w*|markets?|stocks?|shares?|wall street|dow|nasdaq|s&p|invest\w*|fed|federal reserve|inflation"
    r"|pric\w+|rates?|interest|tax\w*|tariffs?|trade|trading|jobs?|unemployment|labor|wages?|pay|paid|salar\w*"
    r"|bank\w*|earnings|profits?|revenue|sales|retail\w*|consumers?|shoppers?|shopping|spending|budget|debt|deficit"
    r"|loans?|mortgages?|credit|crypto\w*|bitcoin|compan(y|ies)|business\w*|ceos?|mergers?|acquir\w*|acquisition"
    r"|deals?|billions?|industry|industries|startups?|ipo|layoffs?|workers?|labor strikes?|oil|gas|energy"
    r"|housing|homebuyers?|rent|insurance|insurers?|401\(k\)|retire\w*|social security|medicaid|gdp|recession"
    r"|supply|shipping|airlines?|flights?|automakers?|recalls?|recalling|chains?|restaurants?|brands?|retailers?"
    r"|tesla|amazon|apple|google|nvidia|walmart|boeing|chips?|chipmakers?|data cent\w*|funding|fund|funds"
    r"|money|dollars?|yen|euro|exports?|imports?|kalshi|polymarket|subscri\w*|streaming|sanctions?"
    r"|factory|factories|manufactur\w*|demand|financ\w*|bills?|fees?|wealth\w*|gold|products?|employ\w*|hiring"
    r"|penny|consumption)\b|\$\d",
    re.I,
)
SPONSORED_BYLINE_RE = re.compile(r"^(partner content|sponsored( content| post)?|paid (content|post)|brand ?studio|presented by\b.*)$", re.I)
TAG_RE = re.compile(r"<[^>]+>", re.S)
WS_RE = re.compile(r"\s+")
SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")



# Editor (Dec 15): AP auto score lines that end on a 30+ point margin with no ranked or
# pro team ("South Dakota State beats Buena Vista 93-39", "... Brown downs Johnson &
# Wales 98-52"). Close games, upsets and football scores (loser under 30) still pass.
BLOWOUT_SCORE_RE = re.compile(r"\b(\d{2,3})-(\d{2,3})$")


def is_blowout_template(head: str) -> bool:
    m = BLOWOUT_SCORE_RE.search(head.strip())
    if not m or min(int(m.group(1)), int(m.group(2))) < 30 or re.search(r"\bNo\. \d|#\d", head) or re.search(r"\b(" + PRO_NICKNAMES + r")\b", head, re.I):
        return False
    return abs(int(m.group(1)) - int(m.group(2))) >= 30


def fail(message: str, code: int = 1) -> None:
    print(f"refresh_feeds.py: {message}", file=sys.stderr)
    raise SystemExit(code)


def today_et() -> str:
    return datetime.now(ET_ZONE).date().isoformat()


def now_et_iso() -> str:
    return datetime.now(ET_ZONE).isoformat(timespec="seconds")


def fetch_bytes(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                payload = res.read()
            if payload[:2] == b"\x1f\x8b":
                # Some feeds (e.g. FOX News) send gzip even when not asked.
                payload = gzip.decompress(payload)
            if payload:
                return payload
            last_error = ValueError("empty response")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
        time.sleep(0.8 * (attempt + 1))
    raise last_error or ValueError("empty response")


def local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if tag.startswith("{") else tag


def child(el: ET.Element, name: str) -> ET.Element | None:
    for c in list(el):
        if local_tag(c.tag) == name:
            return c
    return None


def child_text(el: ET.Element, name: str) -> str:
    c = child(el, name)
    if c is None or c.text is None:
        return ""
    return c.text.strip()


def item_link(el: ET.Element) -> str:
    # RSS <link>text</link> or Atom <link href>
    for c in list(el):
        if local_tag(c.tag) != "link":
            continue
        href = (c.get("href") or "").strip()
        rel = (c.get("rel") or "alternate").strip()
        text = (c.text or "").strip()
        if href and rel in ("alternate", ""):
            return href
        if href and not rel:
            return href
        if text.startswith("http"):
            return text
    # Some Atom entries use link rel=alternate after other links
    for c in list(el):
        if local_tag(c.tag) == "link" and (c.get("href") or "").startswith("http"):
            return c.get("href", "").strip()
    guid = child(el, "guid")
    if guid is not None and (guid.get("isPermaLink") or "true").lower() == "true":
        if guid.text and guid.text.strip().startswith("http"):
            return guid.text.strip()
    return ""


def parse_when(el: ET.Element) -> str:
    for name in ("pubDate", "published", "updated", "date"):
        raw = child_text(el, name)
        if not raw:
            continue
        try:
            dt = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            try:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(ET_ZONE).isoformat(timespec="seconds")
    return ""


def strip_html(raw: str) -> str:
    text = html.unescape(TAG_RE.sub(" ", raw or ""))
    text = WS_RE.sub(" ", text).strip()
    return text


# Editor (Nov 26): Yahoo/USA TODAY network summaries can open with a photo
# credit ("IMAGN IMAGES via Reuters Connect Gabe Landeskog didn't ...").
PHOTO_CREDIT_RE = re.compile(r"^(?:IMAGN IMAGES|Imagn Images|USA TODAY Sports|Getty Images)(?: via Reuters Connect)?\s*[-|:]?\s*")


# Editor (Dec 30): full-content feeds begin with figures/photo captions, and NPR
# image alt text can contain ">". Parse HTML so captions and markup stay out.
IMAGE_CREDIT_RE = re.compile(r"\(\s*(?:image|photo)\s+credit\s*:.*?\)(?:\s*|$)", re.I | re.S)


class SummaryHTMLParser(HTMLParser):
    def __init__(self, drop_figures: bool = True):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.drop_figures = drop_figures
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if self.drop_figures and tag in ("figure", "figcaption"):
            self.hidden += 1
        self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.drop_figures and tag in ("figure", "figcaption") and self.hidden:
            self.hidden -= 1
        self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def handle_comment(self, data):
        self.parts.append(" ")


def summary_text(raw: str, drop_figures: bool = True) -> str:
    parser = SummaryHTMLParser(drop_figures)
    parser.feed(raw or "")
    parser.close()
    text = "".join(parser.parts)
    text = IMAGE_CREDIT_RE.sub(" ", text)
    return WS_RE.sub(" ", text).strip()


# Abbreviations that normally continue a sentence. Month names and "No." only
# continue before a number; ambiguous U.S.-style endings are handled below.
TITLE_ABBREV_RE = re.compile(r"(?:^|[\s(])(?:Mr|Mrs|Ms|Dr|Prof|Gen|Sen|Rep|Gov|Lt|Col|Sgt|Capt|Cmdr|Adm|Rev|St|Mt|Ft|Sr|Jr|vs|Vs)\.$")
NUMBER_ABBREV_RE = re.compile(r"(?:^|[\s(])(?:No|Nos|Vol|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.$")
INITIAL_RE = re.compile(r"(?:^|[\s(])(?:[A-Z]\.)+$")


def summary_sentences(text: str) -> list[str]:
    parts = [p.strip() for p in SENTENCE_RE.split(text) if p.strip()]
    out: list[str] = []
    for part in parts:
        if out:
            prev = out[-1]
            join = False
            if NUMBER_ABBREV_RE.search(prev) and re.match(r"\d", part):
                join = True
            elif TITLE_ABBREV_RE.search(prev):
                # Jr./Sr. can end a sentence; join only when the next word continues it.
                if re.search(r"(?:Jr|Sr)\.$", prev):
                    join = bool(re.match(r"[a-z,(]", part))
                else:
                    join = True
            elif INITIAL_RE.search(prev):
                # "U.S. ambassador", "J. K. Rowling"; leave a real sentence end
                # such as "... to the U.S. President Trump ..." split when possible.
                if re.match(r"[a-z0-9]", part):
                    join = True
                elif re.search(r"(?:^|[\s(])[A-Z]\.$", prev) and re.match(r"[A-Z]", part):
                    join = True
                elif (m := re.search(r"(?:^|[\s(])((?:[A-Z]\.){2,3})$", prev)) and re.match(r"[A-Z][a-z]", part) and m.group(1) not in {"U.S.", "U.K.", "D.C.", "U.N.", "E.U.", "L.A.", "N.Y.", "N.C.", "A.M.", "P.M."}:
                    # Editor (Dec 31): "tied A.J. Green for second ..." must not end at "A.J.".
                    join = True
            elif re.match(r"[a-z]", part) and prev.endswith("."):
                join = True
            if join:
                out[-1] = prev + " " + part
                continue
        out.append(part)
    return out


def summarize(raw: str, headline: str = "") -> str:
    raw = raw or ""
    text = summary_text(raw)
    if not text:
        text = summary_text(raw, drop_figures=False)
    if not text:
        return ""
    text = PHOTO_CREDIT_RE.sub("", text)
    # Drop a leading headline echo
    if headline and text.lower().startswith(headline.lower()):
        text = text[len(headline) :].lstrip(" -–—:|")
        # Syndicated Yahoo items may follow the repeated headline with an
        # attribution line before the actual article text.
        text = re.sub(
            r"^(?:(?:originally )?appeared (?:first )?on |appeared first on )"
            r"[^.]{1,60}?\s*\.\s*(?:Add [^.]{1,60}? as a Preferred Source by clicking here\s*\.\s*)?",
            "",
            text,
            flags=re.I,
        )
    # Editor (Dec 31): WordPress excerpt marker "[…]" -> a single clean ellipsis.
    # Prefer the complete preceding sentence when the second sentence is cut off.
    excerpt = re.search(r"\s*\[(?:…|\.\.\.)\]\s*$", text)
    if excerpt:
        text = text[:excerpt.start()].rstrip(" ,;:") + "…"
    parts = summary_sentences(text)
    if not parts:
        return text[:320]
    if excerpt and len(parts) == 2 and re.search(r'[.!?]["”’\')]*$', parts[0]) and len(parts[0]) <= 360:
        return parts[0]
    summary = " ".join(parts[:2])
    if len(summary) > 360:
        if len(parts[0]) <= 360:
            return parts[0]
        summary = summary[:357].rsplit(" ", 1)[0] + "…"
    return summary


def parse_feed(payload: bytes) -> list[dict]:
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise ValueError(f"invalid XML: {exc}") from exc
    items: list[ET.Element] = []
    for el in root.iter():
        if local_tag(el.tag) in ("item", "entry"):
            items.append(el)
    out = []
    for el in items:
        title = strip_html(child_text(el, "title"))
        link = item_link(el)
        # Atom may put summary/content in those tags
        desc = child_text(el, "description") or child_text(el, "summary") or child_text(el, "content")
        encoded = None
        for c in list(el):
            if local_tag(c.tag) in ("encoded", "content") and (c.text or "").strip():
                encoded = c.text
                break
        body = encoded or desc
        if not title or not link.startswith("http"):
            continue
        # Editor (Nov 30): sponsored posts carry a partner byline (Variety biz
        # "Partner Content" Jupiter Festival recap held a Media slot 19 runs).
        if SPONSORED_BYLINE_RE.search(strip_html(child_text(el, "creator"))):
            continue
        # Editor (Nov 23, night): syndicating feeds (Yahoo Sports) name the
        # original outlet in <source> / dc:publisher.
        origin = child_text(el, "source") or child_text(el, "publisher")
        # Editor (Dec 6): RSS <category> tags. Variety tags paid partner pieces with a
        # "<Name> Partner" category but a normal byline ("How TikTok Became Music's
        # Ultimate Discovery and Fandom Engine" = "Tiktok Hitmakers Partner", Media
        # 29/30 runs Dec 5; "UA Partner", "Stark Motion Partner").
        categories = [strip_html(c.text or "") for c in list(el) if local_tag(c.tag) == "category"]
        if any(SPONSORED_CATEGORY_RE.search(c) for c in categories):
            continue
        out.append(
            {
                "origin": strip_html(origin),
                "categories": categories,
                "headline": title,
                "summary": summarize(body, title),
                "url": link.split("?", 1)[0] if "utm_" in link else link,
                "published": parse_when(el),
            }
        )
    return out


def url_matches(url: str, prefer: list[str] | None) -> bool:
    if not prefer:
        return True
    path = urllib.parse.urlparse(url).path.lower()
    return any(token.lower() in path or token.lower() in url.lower() for token in prefer)


def looks_like_ai(story: dict) -> bool:
    blob = f"{story.get('headline') or ''} {story.get('summary') or ''} {story.get('url') or ''}"
    return bool(AI_RE.search(blob))


# Editor (Dec 4): Yahoo stat/notes blurbs whose "headline" is a cut-off first sentence
# ("The 76ers scored 39 points on 11-39 FG (28%) in the …", "Multiple league sources,
# speaking on the condition of …"). A space before the ellipsis = truncated sentence;
# real headlines ending "Comedy…" (no space) still pass.
TRUNCATED_HEAD_RE = re.compile(r"\s(…|\.\.\.)\s*$")


def is_junk(story: dict) -> bool:
    head = story.get("headline") or ""
    return bool(JUNK_URL_RE.search(story.get("url") or "") or JUNK_HEAD_RE.search(head) or TRUNCATED_HEAD_RE.search(head))


# Editor (Nov 23): sports items that leak into News / Politics (ABC's politics
# feed carries AP NFL features under /Politics/wireStory/; BBC News carries BBC
# Sport videos). Matched by URL path and sports vocabulary, not team names.
SPORTS_URL_RE = re.compile(r"/sports?/|//sports?\.|/sport-|cbssports\.com|espn\.com", re.I)
SPORTS_TERMS_RE = re.compile(
    r"\b(NFL|NBA|NHL|MLB|WNBA|NWSL|MLS|NCAA|CFP|quarterbacks?|linebackers?|running backs?|wide receivers?|"
    r"tight ends?|cornerbacks?|touchdowns?|TDs?|field goals?|interceptions?|run game|passing game|"
    r"offensive coordinator|defensive coordinator|head coach|halftime|overtime win|playoffs?|postseason|"
    r"goalkeeper|goalie|striker|midfielder|hat[- ]trick|Premier League|La Liga|Serie A|Bundesliga|"
    r"Champions League|Europa League|World Cup qualif\w*|Grand Slam|PGA Tour|LPGA|Ryder Cup|No\.? 1 in golf|NASCAR|UFC|"
    r"(first|second) (NFL|NBA|career) start|QB|LB|WR|RB|CB|AFC|NFC|"
    r"[Cc]ollege football picks|Football Bowl Subdivision|FBS|(SEC|ACC|Big Ten|Big 12) championship games?|"  # Editor (Dec 2)
    r"kickers?|punters?|rushing yards|won \d+ straight|division lead|bye week|(from|after|out of|coming off) the bye|road (games?|wins?|loss(es)?)|wild[- ]card (race|spot|berth|round)|\d+-game (skid|winning streak|losing streak))\b|"
    r"\b[Oo]ffense\b.*\b[Dd]efense\b|\b[Dd]efense\b.*\b[Oo]ffense\b|"
    r"\b(Super Bowl|FIFA|LIV|PGA|snapped an? [\w-]+ (losing|winning) streak|"
    r"\d{1,3}-\d{1,3} (?:(?:\d?OT|overtime|shootout) )?(win|victory|loss|defeat))\b|\bon offense\b"
)


# Editor (Dec 11): AP game features filed under ABC /Politics/wireStory/ that use
# no league word ("Vikings defense meets the moment again ... vs. Pats" held
# Politics 8 runs). News/Politics guard only (never applied to Sports): a pro
# team nickname that is unambiguous outside sports, in the headline, plus a
# game word in headline or summary. Ambiguous nicknames (Senators, Bills,
# Commanders, Patriots, Giants, Jets, Hurricanes, Cardinals ...) are left out.
NEWS_TEAM_HEAD_RE = re.compile(
    r"\b(Celtics|Hornets|Cavaliers|Cavs|Mavericks|Mavs|Nuggets|Pistons|Pacers|Clippers|Lakers|Grizzlies|"
    r"Timberwolves|Pelicans|Knicks|76ers|Sixers|Trail Blazers|Spurs|Raptors|Bruins|Sabres|Blackhawks|"
    r"Blue Jackets|Red Wings|Oilers|Canadiens|Flyers|Penguins|Kraken|Maple Leafs|Canucks|Golden Knights|"
    r"Falcons|Ravens|Bengals|Browns|Cowboys|Broncos|Packers|Texans|Colts|Jaguars|Raiders|Chargers|Dolphins|"
    r"Vikings|Steelers|49ers|Niners|Seahawks|Buccaneers|Bucs|Pats|Yankees|Mets|Dodgers|Red Sox|Cubs|"
    r"White Sox|Phillies|Astros|Braves|Padres|Mariners|Orioles|Blue Jays)\b"
)
NEWS_GAME_CONTEXT_RE = re.compile(
    r"\b(defen[cs]e|defensive|offense|offensive|vs\.?|coach(es|ing)?|games?|season|starters?|rookies?|wins?|"
    r"loss|beat|beats|rout|routs|scores?|scored|injur\w+|lineup|roster|sweep|streak|draft|playoffs?)\b",
    re.I,
)

# Editor (Dec 12): game recaps with no league word or pro nickname (e.g. CBS News
# "Army outduels Navy in 27-24 thriller" in News). Replay vs 2,484 News/Politics
# headlines since Oct 1: only that item newly matches.
NEWS_GAME_SCORE_RE = re.compile(
    r"\boutduel(s|ed)?\b|\b\d{1,3}-\d{1,3} (thriller|nail-?biter|classic|rout|blowout|shootout|upset|"
    r"double-overtime|overtime|OT)\b",
    re.I,
)


# Editor (Dec 14): ABC filed an AP NFL feature under /Politics/wireStory/ with no
# league word and an ambiguous nickname in the headline ("Glenn again defends
# Jets' all-out blitz call but understands criticism of the failed play").
# Football-only play vocabulary, News/Politics guard only (never applied to
# Sports). Advertising/media "blitz" is not matched.
NEWS_FOOTBALL_PLAY_RE = re.compile(
    r"\b(all-out blitz|(safety|corner(back)?|defensive|zone|fire[- ]zone) blitz|"
    r"blitz(ed|es|ing)? (call|package|pickup|the quarterback)|"
    r"(defensive|offensive) play[- ]call(er|ing)?s?|play[- ]calling|snap counts?|"
    r"(third|fourth)[- ]and[- ](inches|\d+))\b",
    re.I,
)


# Editor (Dec 14, night): AP NFL features under ABC /Politics/wireStory/ kept
# slipping past the nickname guard ("Injuries are growing concern for Bears
# heading into a matchup with the Bills", "Ravens keep finding new ways to
# lose in the same fashion"). AP summaries name the full team ("The Chicago
# Bears", "the Baltimore Ravens"), so a full city + nickname name in headline
# or summary marks a sports item. Politics guard only: in News the replay hit
# real stories (athlete obituaries, a pitch-rigging verdict, a food-bank piece).
_NFL_FULL = (
    "Arizona Cardinals|Atlanta Falcons|Baltimore Ravens|Buffalo Bills|Carolina Panthers|Chicago Bears|"
    "Cincinnati Bengals|Cleveland Browns|Dallas Cowboys|Denver Broncos|Detroit Lions|Green Bay Packers|"
    "Houston Texans|Indianapolis Colts|Jacksonville Jaguars|Kansas City Chiefs|Las Vegas Raiders|"
    "Los Angeles Chargers|Los Angeles Rams|Miami Dolphins|Minnesota Vikings|New England Patriots|"
    "New Orleans Saints|New York Giants|New York Jets|Philadelphia Eagles|Pittsburgh Steelers|"
    "San Francisco 49ers|Seattle Seahawks|Tampa Bay Buccaneers|Tennessee Titans|Washington Commanders"
)
_NBA_FULL = (
    "Atlanta Hawks|Boston Celtics|Brooklyn Nets|Charlotte Hornets|Chicago Bulls|Cleveland Cavaliers|"
    "Dallas Mavericks|Denver Nuggets|Detroit Pistons|Golden State Warriors|Houston Rockets|Indiana Pacers|"
    "Los Angeles Clippers|Los Angeles Lakers|Memphis Grizzlies|Miami Heat|Milwaukee Bucks|"
    "Minnesota Timberwolves|New Orleans Pelicans|New York Knicks|Oklahoma City Thunder|Orlando Magic|"
    "Philadelphia 76ers|Phoenix Suns|Portland Trail Blazers|Sacramento Kings|San Antonio Spurs|"
    "Toronto Raptors|Utah Jazz|Washington Wizards"
)
_NHL_MLB_FULL = (
    "Anaheim Ducks|Boston Bruins|Buffalo Sabres|Calgary Flames|Carolina Hurricanes|Chicago Blackhawks|"
    "Colorado Avalanche|Columbus Blue Jackets|Dallas Stars|Detroit Red Wings|Edmonton Oilers|Florida Panthers|"
    "Minnesota Wild|Montreal Canadiens|Nashville Predators|New Jersey Devils|New York Islanders|"
    "New York Rangers|Ottawa Senators|Philadelphia Flyers|Pittsburgh Penguins|San Jose Sharks|"
    "Seattle Kraken|St\\. Louis Blues|Tampa Bay Lightning|Toronto Maple Leafs|Utah Mammoth|"
    "Vancouver Canucks|Vegas Golden Knights|Washington Capitals|Winnipeg Jets|"
    "Baltimore Orioles|Boston Red Sox|New York Yankees|Tampa Bay Rays|Toronto Blue Jays|Chicago White Sox|"
    "Cleveland Guardians|Detroit Tigers|Kansas City Royals|Minnesota Twins|Houston Astros|Los Angeles Angels|"
    "Seattle Mariners|Texas Rangers|Atlanta Braves|Miami Marlins|New York Mets|Philadelphia Phillies|"
    "Washington Nationals|Chicago Cubs|Cincinnati Reds|Milwaukee Brewers|Pittsburgh Pirates|"
    "St\\. Louis Cardinals|Arizona Diamondbacks|Colorado Rockies|Los Angeles Dodgers|San Diego Padres|"
    "San Francisco Giants"
)
NEWS_FULL_TEAM_RE = re.compile(r"\b(" + _NFL_FULL + "|" + _NBA_FULL + "|" + _NHL_MLB_FULL + r")\b")


def is_sports_item(story: dict) -> bool:
    if SPORTS_URL_RE.search(story.get("url") or ""):
        return True
    head = story.get("headline") or ""
    blob = f"{head} {story.get('summary') or ''}"
    if NEWS_TEAM_HEAD_RE.search(head) and NEWS_GAME_CONTEXT_RE.search(blob):
        return True
    if NEWS_GAME_SCORE_RE.search(head):
        return True
    if NEWS_FOOTBALL_PLAY_RE.search(blob):
        return True
    return bool(SPORTS_TERMS_RE.search(blob))


# Editor (Nov 23): Dave wants Sports to be about actual games. Stories are tiered
# (0 result/recap, 1 preview or standings/playoff stakes, 2 other on-field news,
# 3 off-field or minor sports) and picked in tier order, freshest first.
GAME_RESULT_RE = re.compile(
    r"(?<![\d-])\d{1,3}-\d{1,3}(?![\d-])|\b(beat|beats|defeat(s|ed)?|tops|rout(s|ed)?|edges?|downs|"
    r"rall(y|ies) past|win over|wins over|victory over|falls? to|stuns?|stunned|upsets?|thrash(es)?|"
    r"draws? with|held to|recap|takeaways|instant analysis|final score|"
    r"late winner|winner|comeback win|in overtime|walk-?off|shutout|clinch(es|ed)?)\b",
    re.I,
)
GAME_PREVIEW_RE = re.compile(
    r"\bvs\.?\b|\bv\b|matchup|showdown|preview|how to watch|what to watch|who plays|kickoff|tip-?off|"
    r"face-?off|clash|set for|first-place battle|battle for|rivalry|week \d+|thanksgiving (games?|schedule)|"
    r"monday night football|sunday night football|thursday night football|\bMNF\b|\bSNF\b|\bTNF\b|"
    r"standings|playoffs?|postseason|clinch|\bCFP\b|bowl game|title game|championship|semifinals?|"
    r"quarterfinals?|knockout|first place|division lead|top seed|no\. \d+",
    re.I,
)
OFF_FIELD_RE = re.compile(
    r"contracts?|extensions?|re-sign|\bsigns?\b|signing|\$\d+(\.\d+)? ?(million|billion|m\b)|trade (rumou?rs?|targets?|candidates?)|"
    r"rumou?rs?|destinations|free agen\w*|mock draft|big board|draft prospects?|fantasy|waivers?|start 'em|sit 'em|"
    r"\bdfs\b|gossip|transfer|keen on|linked with|opinion|column|\bshould\b|grades|\bquiz(?:zes)?\b|\bcrosswords?\b|winners and losers|"
    r"power rankings?|podcast|newsletter|athlete of the week|\bvote\b|home decor|sweatshirt|\bwears\b|outfit|"
    r"fashion|girlfriend|wedding|mansion|tattoo|livid|hypocrisy|stadium (drama|deal|plans?)|ownership|"
    r"co-owner|suspend\w*|\bfires?\b|\bfired\b|\bhires?\b|\bhired\b|appoint\w*|coaching (bond|carousel|search)|"
    r"part ways|interview|books? we love|recipe|thanksgiving meal|documentary",
    re.I,
)
# Major leagues only: NFL, NBA, NHL, MLB, college football/basketball, soccer.
MINOR_SPORT_RE = re.compile(
    r"/(rugby-union|rugby-league|cricket|motorsport|formula1|golf|tennis|boxing|mma|ufc|nascar|cycling|"
    r"athletics|darts|snooker|horse-racing|olympics|wrestling)/|\b(rugby|cricket|motogp|formula 1|\bF1\b|"
    r"nascar|ufc|mma|golf|tennis|boxing|darts|snooker|wrestling|cycling|atp|wta|pga|lpga|grand prix|ryder cup|"
    # Editor (Dec 4): volleyball recaps ("Oregon Ducks Volleyball: ... Recap" ranked as a
    # tier-0 result), Texas prep volleyball finals, Baja 1000 desert-racing feature.
    r"volleyball|softball|lacrosse|field hockey|water polo|swimming|gymnastics|off-road|desert racing|"
    r"baja 1000|motocross|supercross)\b",
    re.I,
)


# Highlight reels / video clips are game content but rank below written results.
HIGHLIGHT_RE = re.compile(r"/videos?/|\bhighlights\b|best plays|\bwatch\b", re.I)


def sports_tier(story: dict) -> int:
    head = story.get("headline") or ""
    blob = f"{head} {story.get('summary') or ''}"
    url = story.get("url") or ""
    if MINOR_SPORT_RE.search(f"{url} {head}") or OFF_FIELD_RE.search(head):
        return 3
    if HIGHLIGHT_RE.search(f"{url} {head}"):
        return 1
    if GAME_RESULT_RE.search(head):
        return 0
    if GAME_PREVIEW_RE.search(head):
        return 1
    if GAME_RESULT_RE.search(blob) and not OFF_FIELD_RE.search(blob):
        return 1
    return 2


def section_rank_key(section: str):
    """Sort key for a section's candidates (newest first; Sports by game tier first)."""
    def newest(s: dict) -> float:
        raw = s.get("published") or ""
        try:
            return -datetime.fromisoformat(raw).timestamp()
        except ValueError:
            return 0.0
    if section == "sports":
        return lambda s: (sports_tier(s), newest(s))
    return newest


def off_rules(story: dict, section: str) -> bool:
    """Editor (Nov 22): section-specific rules (junk, Sports local/template, TV off-topic)."""
    head = story.get("headline") or ""
    if is_junk(story):
        return True
    if section == "news" and JUNK_NEWS_RE.search(head):
        return True
    if section == "politics" and NEWS_FULL_TEAM_RE.search(f"{story.get('headline') or ''} {story.get('summary') or ''}"):
        return True
    if section in ("news", "politics") and is_sports_item(story):
        return True
    if section == "sports" and (
        is_philly(story) or SPORTS_TEMPLATE_RE.search(head) or SPORTS_BETTING_RE.search(head)
        or is_blowout_template(head)
    ):
        return True
    if section == "tv" and TV_OFF_RE.search(f"{story.get('url') or ''} {head}"):
        return True
    if section == "movies" and MOVIES_OFF_RE.search(story.get("url") or ""):
        return True
    if section in ("tv", "media") and ENT_NEWS_OFF_RE.search(head):
        return True
    if section in ("tv", "movies", "media") and WATCH_GUIDE_RE.search(head):
        return True
    return False


def is_philly(story: dict) -> bool:
    """Sports-only guard: local Philadelphia-area outlets or local prep roundups (Philly teams themselves are allowed)."""
    blob = f"{story.get('headline') or ''} {story.get('summary') or ''} {story.get('url') or ''}"
    outlet = f"{story.get('url') or ''} {story.get('source') or ''} {story.get('origin') or ''}"
    return bool(
        LOCAL_OUTLET_RE.search(outlet)
        or LOCAL_SPORTS_RE.search(blob)
        or LOCAL_ORIGIN_RE.search(story.get("origin") or "")
    )


def verify_url(url: str, timeout: int = 12) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    target = url
    for _ in range(6):
        p = urllib.parse.urlparse(target)
        if p.scheme not in ("http", "https") or not p.netloc:
            return False
        path = p.path or "/"
        if p.query:
            path += "?" + p.query
        try:
            import http.client

            cls = http.client.HTTPSConnection if p.scheme == "https" else http.client.HTTPConnection
            conn = cls(p.netloc, timeout=timeout)
            conn.request(
                "GET",
                path,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Connection": "close",
                },
            )
            res = conn.getresponse()
            status = res.status
            location = res.getheader("Location")
            res.read(256)
            conn.close()
        except (OSError, http.client.HTTPException, ValueError):
            return False
        if status in (301, 302, 303, 307, 308) and location:
            target = urllib.parse.urljoin(target, location)
            continue
        return 200 <= status < 400
    return False


def load_day(path: Path) -> dict:
    if not path.is_file():
        return {"date": path.stem, "sections": []}
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        fail(f"{path} is not a JSON object")
    return data


def existing_stories(day: dict, section_id: str) -> list[dict]:
    for sec in day.get("sections") or []:
        if sec.get("id") == section_id:
            return list(sec.get("stories") or [])
    return []


def existing_posts(day: dict) -> list[dict]:
    for sec in day.get("sections") or []:
        if sec.get("id") == "x":
            return list(sec.get("posts") or [])
    return []


def headline_key(story: dict) -> str:
    """Editor: same wire story under different URLs (e.g. AP on NPR and ABC)."""
    return "h:" + re.sub(r"\W+", " ", (story.get("headline") or "").lower()).strip()


STOP_WORDS = set("the a an and or of to in on at for with by from as is are was be after over into says say said new its his her their this that".split())


def headline_words(story: dict) -> frozenset:
    words = re.sub(r"[^\w\s]", " ", (story.get("headline") or "").lower()).split()
    return frozenset(w for w in words if len(w) > 2 and w not in STOP_WORDS)


HEADLINE_FIGURE_RE = re.compile(r"\$?(\d[\d,.]*)")


def headline_figures(story: dict) -> frozenset:
    """Editor (Dec 3): distinctive figures ("$415", "3,000") for near-dup checks.

    headline_words drops numbers, so "YouTube Will Pay $415 Million for Oscars..."
    (TV) and "YouTube's $415 Million Oscars Deal Revealed..." (Media) shared only
    4 words and both ran 3 times. Years and 1-2 digit numbers are ignored.
    """
    out = set()
    for raw in HEADLINE_FIGURE_RE.findall(story.get("headline") or ""):
        n = raw.rstrip(".,").replace(",", "")
        if re.fullmatch(r"(19|20)\d\d", n) or len(n.replace(".", "")) < 3:
            continue
        out.add("#" + n)
    return frozenset(out)


# Editor (Dec 30): "storm"/"storms" and a shared two-word phrase plus one more
# headline word missed duplicates (News/TV Rose Parade postponement).
DEDUP_FILLER = {"due", "ever", "time", "times", "amid", "over", "during", "into"}
DEDUP_PHRASE_STOP = {
    "trump", "white", "house", "posts", "post", "new", "says", "said", "say",
    "report", "reports", "first", "after", "year", "years", "today", "week",
    "weeks", "america", "american", "president", "chief", "people", "time",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
}


def dedup_singular(w: str) -> str:
    if w.startswith(("!", "#", "@")) or len(w) < 4:
        return w
    if w in {"news", "series", "politics"} or w.endswith(("ss", "us", "is", "ics")):
        return w
    if w.endswith(("ches", "shes", "sses", "xes")):
        return w[:-2]
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("s"):
        return w[:-1]
    return w


# Editor (Dec 31): duplicates with differently worded headlines (Canada/Canadian
# and copper tariffs; quoted "mutual respect"). Title-case work titles are excluded.
DETAIL_ALIASES = {
    "britain": "britain", "british": "britain",
    "canada": "canada", "canadian": "canada", "canadians": "canada",
    "china": "china", "chinese": "china",
    "cuba": "cuba", "cuban": "cuba", "cubans": "cuba",
    "europe": "europe", "european": "europe",
    "india": "india", "indian": "india",
    "iran": "iran", "iranian": "iran",
    "israel": "israel", "israeli": "israel",
    "russia": "russia", "russian": "russia", "russians": "russia",
    "ukraine": "ukraine", "ukrainian": "ukraine", "ukrainians": "ukraine",
}
DETAIL_STOP = set(
    """2026 2027 trump trumps us says said new will year years first after over amid
    president people today week monday tuesday wednesday thursday friday saturday sunday
    million millions billion billions percent""".split()
)
SPOKEN_QUOTE_RE = re.compile(r"""(?:(?<![\w])['‘]|[“"])([^'’‘“”"]{5,70})(?:['’]|[”"])""")


def detail_tokens(story: dict) -> set[str]:
    head = story.get("headline") or ""
    out: set[str] = set()
    for m in SPOKEN_QUOTE_RE.finditer(head):
        ws = re.findall(r"[A-Za-z]+", m.group(1))
        if len(ws) >= 2 and all(w[0].islower() for w in ws):
            out.add("@quote:" + " ".join(ws).lower())
    hw = head.lower().replace("'s", " ").replace("’s", " ")
    words = set()
    for w in re.findall(r"[a-z]+", hw):
        w = DETAIL_ALIASES.get(w, w)
        w = dedup_singular(w)
        w = DETAIL_ALIASES.get(w, w)
        if len(w) >= 3 and w not in DETAIL_STOP and w not in HEADLINE_WORD_STOP:
            words.add(w)
    if "tariff" in words:
        pcts = re.findall(r"(\d+(?:\.\d+)?)\s*%", head)
        if pcts:
            out.add("@tariff")
            out.update("@tariffword:" + w for w in words)
            out.update("@tariffpct:" + pct for pct in pcts)
    return out


# Editor (Jan 1, 2027): same postponed event ("postponed" vs "delayed"),
# announced military strikes, and annual TV premiere guides.
DELAY_WORD_RE = re.compile(r"\b(postpon(?:e|es|ed|ement)|delay(?:s|ed)?|reschedul(?:e|es|ed))\b", re.I)
DELAYED_EVENT_RE = re.compile(r"\b([A-Z][\w’'-]+)\s+(?i:(parade|bowl|festival|premiere|marathon))\b")
COUNTRIES_TARGET = r"(iran|cuba|venezuela|north korea|yemen|syria|russia|ukraine|iraq|lebanon)"
LAUNCH_STRIKE_RE = re.compile(
    r"\blaunch(?:es|ed)?\s+(?:[\w-]+\s+){0,3}?(?:airstrikes?|air strikes?|strikes?)\s+(?:on|against)\s+"
    + COUNTRIES_TARGET + r"\b", re.I)
HIT_STRIKE_RE = re.compile(
    r"\bhits?\s+" + COUNTRIES_TARGET + r"\s+with\b[^.]{0,60}?\b(?:airstrikes?|strikes?|missiles?)\b", re.I)


DIRECT_STRIKE_RE = re.compile(
    r"\b(?:u\.s\.|us|united states|israel)(?:\s*(?:,|and)\s*(?:u\.s\.|us|israel))*"
    r"\s+(?:strikes|struck)\s+" + COUNTRIES_TARGET + r"\b", re.I)
CONDUCT_STRIKE_RE = re.compile(
    r"\bconduct(?:s|ed|ing)?\s+(?:[\w-]+\s+){0,3}?(?:airstrikes?|strikes?)\s+(?:on|against)\s+"
    + COUNTRIES_TARGET + r"\b", re.I)


def event_detail_tokens(head: str) -> set[str]:
    out: set[str] = set()
    if DELAY_WORD_RE.search(head):
        for m in DELAYED_EVENT_RE.finditer(head):
            name = m.group(1).lower().replace("’", "'")
            if name in {"the", "a", "an", "this", "that", "after", "delayed", "postponed", "historic"}:
                continue
            out.add(f"@event:delay:{name} {m.group(2).lower()}")
    if not re.search(r"\b(will|may|might|could|would|not|threatens?|plans?)\b", head, re.I):
        for rx in (LAUNCH_STRIKE_RE, HIT_STRIKE_RE, DIRECT_STRIKE_RE, CONDUCT_STRIKE_RE):
            for m in rx.finditer(head):
                out.add("@event:strike:" + m.group(1).lower())
    if re.search(r"\bpremiere dates\b", head, re.I):
        for y in re.findall(r"\b20\d\d\b", head):
            out.add("@event:premiere:" + y)
    return out


def details_duplicate(a: set[str], b: set[str]) -> bool:
    common = a & b
    if any(t.startswith("@event:") for t in common):
        return True
    if any(t.startswith("@quote:") for t in common):
        return True
    if "@tariff" in common and any(t.startswith("@tariffpct:") for t in common):
        return sum(t.startswith("@tariffword:") for t in common) >= 2
    return False


def dedup_tokens(story: dict, section_id: str) -> frozenset:
    out = headline_words(story) | headline_figures(story) | headline_events(story)
    if section_id == "sports":
        return out | {"@sports"}
    head = (story.get("headline") or "").lower().replace("'s", " ").replace("’s", " ")
    ts = [dedup_singular(t) for t in re.findall(r"[a-z0-9]+", head)]
    phrases = set()
    for a, b in zip(ts, ts[1:]):
        if any(len(t) < 3 or t.isdigit() or t in HEADLINE_WORD_STOP or t in DEDUP_PHRASE_STOP for t in (a, b)):
            continue
        phrases.add("@phrase:" + a + " " + b)
    return out | phrases | detail_tokens(story) | event_detail_tokens(story.get("headline") or "")


def near_duplicate(a: frozenset, b: frozenset) -> bool:
    a_extra = {t for t in a if t.startswith("@")}
    b_extra = {t for t in b if t.startswith("@")}
    a = frozenset(a - a_extra)
    b = frozenset(b - b_extra)
    if _near_duplicate(a, b):
        return True
    na = frozenset(dedup_singular(t) for t in a)
    nb = frozenset(dedup_singular(t) for t in b)
    if (na != a or nb != b) and _near_duplicate(na, nb):
        return True
    if "@sports" not in a_extra | b_extra and details_duplicate(a_extra, b_extra):
        return True
    common = a_extra & b_extra
    if any(t.startswith("@phrase:") for t in common) and "@sports" not in a_extra | b_extra:
        ha = {t for t in na if not t.startswith(("!", "#")) and t not in DEDUP_FILLER}
        hb = {t for t in nb if not t.startswith(("!", "#")) and t not in DEDUP_FILLER}
        shared = len(ha & hb)
        if shared >= 3 and shared / max(1, min(len(ha), len(hb))) >= 0.5:
            return True
    return False


def _near_duplicate(a: frozenset, b: frozenset) -> bool:
    """Editor (Nov 21): same story, lightly reworded headline (e.g. CBS vs ABC wire)."""
    # Editor (Dec 13): "!event:place" tokens from headline_events — the same
    # disaster in the same place is one story however it is worded.
    if any(t.startswith("!") for t in a & b):
        return True
    a = frozenset(t for t in a if not t.startswith("!"))
    b = frozenset(t for t in b if not t.startswith("!"))
    small = min(len(a), len(b))
    if small < 4:
        return False
    shared = len(a & b)
    # Editor (Dec 24): 4+ shared words covering >=65% of the shorter headline catches
    # reworded duplicates like CBS/ABC Trump export-controls bill and Frankie Valli
    # (5/5 true duplicates, 0 false positives across Nov-Dec 24 replay).
    return shared / small >= 0.8 or (shared >= 5 and shared / small >= 0.4) or (shared >= 4 and shared / small >= 0.65)


# Editor (Dec 13): CBS "Earthquake in northwestern China kills more than 3 dozen
# people" and BBC "39 dead in earthquake in north-west China - state media"
# share only two words, so word overlap missed them and both would sit in News.
DISASTER_FAMILIES = (
    ("quake", re.compile(r"\b(earthquakes?|quakes?|aftershocks?|tremors?)\b", re.I)),
    ("storm", re.compile(r"\b(hurricanes?|typhoons?|cyclones?|tornado(e?s)?|blizzards?)\b", re.I)),
    ("fire", re.compile(r"\b(wildfires?|bushfires?|forest fires?)\b", re.I)),
    ("flood", re.compile(r"\b(floods?|flooding|landslides?|mudslides?)\b", re.I)),
    ("tsunami", re.compile(r"\btsunamis?\b", re.I)),
    ("volcano", re.compile(r"\b(volcan\w*|eruptions?)\b", re.I)),
    ("explosion", re.compile(r"\bexplosions?\b", re.I)),
)
DISASTER_WORD_RE = re.compile(
    r"^(earthquakes?|quakes?|aftershocks?|tremors?|hurricanes?|typhoons?|cyclones?|tornado(e?s)?|blizzards?"
    r"|wildfires?|bushfires?|forest|fires?|floods?|flooding|landslides?|mudslides?|tsunamis?|volcan\w*|eruptions?"
    r"|explosions?|dead|deaths?|killed|kills|toll|strong|deadly|magnitude|massive|state|media|officials?)$"
)


# Capitalized "Hurricanes" (NHL / Miami teams) and "Blizzard" (the game studio)
# are not weather.
DISASTER_NOT_RE = re.compile(r"\bHurricanes\b|\bBlizzard(?!s)\b")
# Words the candidate pool also uses in lowercase (set by build_sections), so a
# title-case headline's ordinary words ("Sets", "Area") are not places.
EVENT_VOCAB: set[str] = set()


def headline_events(story: dict) -> frozenset:
    """Editor (Dec 13): "!family:place" tokens for disaster headlines (see above)."""
    head = DISASTER_NOT_RE.sub(" ", story.get("headline") or "")
    fams = [name for name, rx in DISASTER_FAMILIES if rx.search(head)]
    if not fams:
        return frozenset()
    places = set()
    for m in ENTITY_RE.finditer(head):
        tok = _norm_entity(m.group(0))
        if len(tok) < 3 or tok.isdigit() or tok in EVENT_VOCAB or tok in HEADLINE_WORD_STOP:
            continue
        if DISASTER_WORD_RE.match(tok):
            continue
        places.add(tok)
    return frozenset(f"!{f}:{p}" for f in fams for p in places)


def is_stale(story: dict, now: datetime | None = None) -> bool:
    raw = story.get("published") or ""
    if not raw:
        return False
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        return False
    now = now or datetime.now(ET_ZONE)
    # Editor (Dec 16): a pubDate more than 6 hours in the future (BBC promo dated
    # its Christmas air date) would sort first all day; treat it as unusable.
    if (when - now).total_seconds() > 6 * 3600:
        return True
    return (now - when).total_seconds() > FRESH_HOURS * 3600


# ---------------------------------------------------------------------------
# Editor (Nov 23): subject-level diversity cap.
# ---------------------------------------------------------------------------
# Editor (Dec 4): digit-led team names (76ers, 49ers) count as subjects too; two
# Hawks-76ers stories were in one Sports slate on Dec 4.
ENTITY_RE = re.compile(r"\b(?:[A-Z][A-Za-z0-9&.\-]*|\d\ders\b)")
# Capitalized words that are not subjects, plus names so common they would
# gut whole sections if capped (the president, Congress, leagues, countries).
TOPIC_STOP = set(
    """
    the a an and or but of to in on at for with by from as is are was were be been it its his her their our your
    this that these those how why what who whom when where which will would can could should may might must
    new after before over under into out up down off about man men woman women city night nation nations
    face did does meet nov dec npr cbs abc bbc cnbc listen lives black auto concert catchup current
    entertainment democratic god than more most not no all any some one two three
    first last next top best big inside watch video live updates update breaking report review reviews exclusive
    says say said told tells ask asks here there just now today tonight week weekend day year years
    monday tuesday wednesday thursday friday saturday sunday january february march april may june july
    august september october november december season episode trailer star stars film films movie movies show
    shows series book album albums tour song songs music news story podcast opinion analysis interview
    ceo president chief former director executive mr mrs ms dr sen rep gov jr sr inc co corp
    war orange tiny desk theft grand spirit fury wives asia lives listen black auto concert catchup
    john david james robert tom nick scott ryan mary ann margaret deborah jason michael chris mike matt
    mark paul peter steve kevin brian jeff jim joe dan tim bill bob george william richard thomas daniel
    sarah jennifer jessica emily elizabeth susan karen lisa laura amy anna kate kim angelo williams jackson
    johnson smith brown jones miller davis wilson moore taylor anderson thomas lee
    trump donald vance biden harris obama us usa u.s america american americans white house congress senate
    democrats democrat republicans republican gop dems federal government state states supreme court
    ai a.i artificial intelligence tech
    nfl nba mlb nhl wnba mls ncaa cfp sec acc big ten premier league college football basketball baseball
    hockey soccer cup world super bowl series championship playoff playoffs game games
    netflix hbo disney hollywood oscar oscars emmy emmys grammy grammys golden globes billboard
    china chinese iran iranian israel israeli gaza ukraine ukrainian russia russian europe european uk britain
    british england canada canadian mexico japan india korea north south east west new york california texas
    washington los angeles san francisco
    alabama alaska arizona arkansas colorado connecticut delaware florida georgia hawaii idaho illinois
    indiana iowa kansas kentucky louisiana maine maryland massachusetts michigan minnesota mississippi
    missouri montana nebraska nevada hampshire jersey mexico carolina dakota ohio oklahoma oregon
    pennsylvania rhode island tennessee utah vermont virginia wisconsin wyoming
    thanksgiving christmas halloween easter hanukkah award awards tease teases fantasy
    """.split()
)
# Editor (Nov 23, night): US state names, holidays and a few generic words were
# turning unrelated stories into one "subject" (Thanksgiving travel + Bears
# injury report + food costs; Michigan football + an Amazon drone in Michigan;
# North Carolina recount + a cat video), so they are exempt like countries.
DEPART_RE = re.compile(
    r"\b(resign(s|ed)?|steps? down|stepping down|out at|ousted|ouster|fired|exits?|departs?|quits?|leaves|removed)\b",
    re.I,
)
HEADLINE_WORD_RE = re.compile(r"[a-z0-9][a-z0-9'\u2019\-]*")
HEADLINE_WORD_STOP = set(
    """
    the a an and or but of to in on at for with by from as is are was were be been it its his her their our your
    this that these those how why what who when where which will would can could should may might must new after
    before over under into out up down off about here what's here's know says say said not no all more most than
    just now today has have had gets get got amid they them he she we you i my me us via one two three first last
    next watch live video
    """.split()
)


def headline_words(story: dict) -> frozenset:
    out = set()
    for w in HEADLINE_WORD_RE.findall((story.get("headline") or "").lower()):
        w = re.sub(r"['\u2019]s$", "", w).strip("'\u2019-")
        if w and w not in HEADLINE_WORD_STOP and not re.fullmatch(r"[\d\-]+", w):
            out.add(w)
    return frozenset(out)


RETURN_RE = re.compile(r"\b(returns?|returned|returning|is back|comes back|reinstat\w*|rehired|comeback)\b", re.I)


# Editor (Nov 29): demonyms map to the country so "Spaniards vote ..." and
# "... Spain's election" count as one subject (Spain's election ran 3 times in
# one edition, twice in Politics, on Nov 29; Indonesia/Indonesian paired in
# Movies on Nov 28). Countries already in TOPIC_STOP are left out on purpose.
DEMONYMS = {
    "spaniard": "spain", "spaniards": "spain", "spanish": "spain",
    "indonesian": "indonesia", "indonesians": "indonesia",
    "french": "france", "german": "germany", "germans": "germany",
    "italian": "italy", "italians": "italy", "brazilian": "brazil", "brazilians": "brazil",
    "venezuelan": "venezuela", "venezuelans": "venezuela", "syrian": "syria", "syrians": "syria",
    "turkish": "turkey", "polish": "poland", "dutch": "netherlands", "irish": "ireland",
    "australian": "australia", "australians": "australia", "argentine": "argentina",
    "argentinian": "argentina", "colombian": "colombia", "cuban": "cuba", "cubans": "cuba",
    "haitian": "haiti", "haitians": "haiti", "filipino": "philippines", "pakistani": "pakistan",
    "afghan": "afghanistan", "lebanese": "lebanon", "egyptian": "egypt", "taiwanese": "taiwan",
    "portuguese": "portugal", "greek": "greece", "swedish": "sweden", "danish": "denmark",
    "norwegian": "norway", "finnish": "finland", "nigerian": "nigeria",
}


def _norm_entity(tok: str) -> str:
    tok = re.sub(r"(['\u2019]s)$", "", tok)
    tok = tok.strip(".-&").replace(".", "").lower()
    return DEMONYMS.get(tok, tok)


def _caps(text: str, vocab: set[str] | None = None) -> set[str]:
    """Capitalized tokens; a sentence-initial word that the corpus also uses in
    lowercase ("Did", "Meet", "How") is not a name."""
    out = set()
    vocab = vocab or set()
    for m in ENTITY_RE.finditer(text or ""):
        tok = _norm_entity(m.group(0))
        if len(tok) < 3 or tok in TOPIC_STOP or tok.isdigit():
            continue
        before = (text[: m.start()]).rstrip()
        initial = not before or before[-1] in ".!?:\"'\u2018\u201c|-\u2014("
        if initial and tok in vocab:
            continue
        out.add(tok)
    return out


LOWER_WORD_RE = re.compile(r"(?<![\w'\u2019])[a-z][a-z0-9\-]+")


def lowercase_vocab(stories: list[dict]) -> set[str]:
    """Words the candidate pool uses in lowercase somewhere (i.e. ordinary words)."""
    vocab: set[str] = set()
    for story in stories:
        vocab.update(LOWER_WORD_RE.findall(f"{story.get('headline') or ''} {story.get('summary') or ''}"))
    return vocab


def story_entities(story: dict, vocab: set[str] | None = None) -> set[str]:
    """Named-entity-ish tokens from the headline and the summary's lead sentence.

    Title-case headlines capitalize every word, so there a token counts only if
    the summary also capitalizes it or the pool never uses it in lowercase."""
    vocab = vocab or set()
    head = story.get("headline") or ""
    summ = story.get("summary") or ""
    words = [w for w in re.findall(r"[A-Za-z][\w'\u2019-]*", head) if len(w) > 3]
    title_case = bool(words) and sum(w[0].isupper() for w in words) / len(words) > 0.6
    head_caps = _caps(head, vocab)
    summ_caps = _caps(summ, vocab)
    if title_case:
        head_caps = {t for t in head_caps if t in summ_caps or t not in vocab}
    lead = SENTENCE_RE.split(summ, 1)[0] if summ else ""
    return head_caps | _caps(lead, vocab)


def hot_subjects(stories: list[dict], vocab: set[str] | None = None) -> set[str]:
    """Entities named in the headlines of >= TOPIC_HOT_MIN distinct candidate stories."""
    counts: dict[str, set[str]] = {}
    for story in stories:
        hk = headline_key(story)
        head_l = (story.get("headline") or "").lower()
        for ent in story_entities(story, vocab):
            if re.search(r"(?<!\w)" + re.escape(ent) + r"(?!\w)", head_l.replace(".", "")):
                counts.setdefault(ent, set()).add(hk)
    return {e for e, keys in counts.items() if len(keys) >= TOPIC_HOT_MIN}


def story_subjects(story: dict, hot: set[str], vocab: set[str] | None = None) -> frozenset:
    return frozenset(story_entities(story, vocab) & hot)


def superseded_keys(stories: list[dict], hot: set[str], vocab: set[str] | None = None) -> set[str]:
    """Headline keys of stories overtaken by a newer development on the same subject.

    1. A departure headline ("Huang resigns", "out at Nvidia") once any story on
       that subject reports a return/reinstatement (feeds often re-stamp old
       items, so publish time alone cannot catch it).
    2. A subject story more than SUPERSEDE_HOURS older than its newest one."""
    by_subject: dict[str, list[dict]] = {}
    for story in stories:
        for ent in story_subjects(story, hot, vocab):
            by_subject.setdefault(ent, []).append(story)
    out: set[str] = set()
    for members in by_subject.values():
        heads = [m.get("headline") or "" for m in members]
        reversal = any(RETURN_RE.search(h) for h in heads)
        newest = max((m.get("published") or "" for m in members), default="")
        newest_dt = None
        try:
            newest_dt = datetime.fromisoformat(newest) if newest else None
        except ValueError:
            pass
        for m in members:
            head = m.get("headline") or ""
            if reversal and DEPART_RE.search(head) and not RETURN_RE.search(head):
                out.add(headline_key(m))
                continue
            raw = m.get("published") or ""
            if newest_dt and raw:
                try:
                    age = (newest_dt - datetime.fromisoformat(raw)).total_seconds()
                except ValueError:
                    continue
                if age > SUPERSEDE_HOURS * 3600:
                    out.add(headline_key(m))
    return out


RUN_RE = re.compile(r"[A-Z][\w.\-]*(?:['\u2019]s)?(?:\s+[A-Z][\w.\-]*(?:['\u2019]s)?)*")


def headline_anchors(story: dict, vocab: set[str] | None = None) -> frozenset:
    """Last word of each capitalized run in the headline when it is a real name
    (never used in lowercase by the pool): "Rep. Jimmy Gomez" -> gomez. Two
    stories in one section that share one are about the same subject even if
    the subject is not hot (e.g. two Gomez resignation stories)."""
    vocab = vocab or set()
    out = set()

    def name_like(tok: str) -> bool:
        return len(tok) >= 3 and tok not in TOPIC_STOP and tok not in vocab and not tok.isdigit()

    for m in RUN_RE.finditer(story.get("headline") or ""):
        words = [_norm_entity(w) for w in m.group(0).split()]
        if name_like(words[-1]):
            out.add(words[-1])
        # Editor (Nov 23, night): title-case headlines make the capitalized run
        # end on an ordinary word ("Bela Bajaria Calls Time ..."), so also use
        # any two adjacent name-like words ("bela bajaria"). Two Bajaria stories
        # sat together in Media for two runs on Nov 23.
        for a, b in zip(words, words[1:]):
            if name_like(a) and name_like(b):
                out.add(a + " " + b)
        # Editor (Nov 24): a title-case headline that opens with a one-word name
        # ("Ninajirachi Drops ...") gives no last-word or pair anchor, so also use
        # a long (6+ letters) name-like first word. Pitchfork and Rolling Stone ran
        # the same Ninajirachi album together in Music for 7 runs on Nov 24.
        if len(words[0]) >= 6 and name_like(words[0]):
            out.add(words[0])
    # Editor (Dec 1): president-named programs ("Trump Account" / "Trump Accounts")
    # give no anchor because "trump" is a stop word and "accounts" is an ordinary
    # word; two CBS Trump Account stories sat together in Economy on Dec 1. Use
    # "<surname> <next capitalized word>" (plural folded) as an anchor.
    for m in PROGRAM_RE.finditer(story.get("headline") or ""):
        nxt = m.group(2).lower()
        if nxt.endswith("s") and len(nxt) > 4:
            nxt = nxt[:-1]
        if nxt not in TOPIC_STOP:
            out.add(m.group(1).lower() + " " + nxt)
    # Editor (Dec 25): single-quoted Title Case work titles (2-5 words, e.g. ‘Home Alone 2’,
    # ‘Heated Rivalry’, ‘Big Brother’, ‘South Park’, ‘The Gilded Age’) count as one subject
    # within a section even when every word is ordinary lowercase vocab.
    # Replay across all 42 daily editions + Dec 10-25 commits: 5/5 true pairs, 0 false positives.
    for m in QUOTED_TITLE_RE.finditer(story.get("headline") or ""):
        raw = m.group(1).strip(" .,;:!?")
        if any(ch in raw for ch in ".!?") or re.search(r"['\u2019](?:t|re|ve|ll|d|m)\b", raw, re.I):
            continue
        toks = re.findall(r"[A-Za-z0-9]+", raw)
        if not (2 <= len(toks) <= 5):
            continue
        if sum(1 for t in toks if t[0].isupper() or t.isdigit() or t.lower() in QUOTED_SMALL_WORDS) < len(toks):
            continue
        norm = " ".join(t.lower() for t in toks)
        if norm not in QUOTED_GENERIC:
            out.add("q:" + norm)
    return frozenset(out)


PROGRAM_RE = re.compile(r"\b(Trump|Biden|Obama)(?![\'\u2019.]) ([A-Z][a-z]+)\b")
QUOTED_TITLE_RE = re.compile(r"(?<!\w)\u2018([A-Z0-9][^\u2018\u2019]{2,45})\u2019(?!\w)")
QUOTED_SMALL_WORDS = {"of", "the", "in", "on", "at", "to", "for", "and", "or", "a", "an", "vs", "with", "from", "by"}
QUOTED_GENERIC = {
    "the best", "no one", "new year", "white house", "black friday", "cyber monday",
    "super bowl", "world cup", "world series", "march madness", "united states",
    "big ten", "red carpet", "box office", "all time", "year end", "game of the year", "love and support",
}


class TopicBudget:
    """Edition-wide subject counter shared by all sections (site order)."""

    def __init__(self, hot: set[str], superseded: set[str], vocab: set[str] | None = None):
        self.hot = hot
        self.superseded = superseded
        self.vocab = vocab or set()
        self.edition: dict[str, int] = {}

    def subjects(self, story: dict) -> frozenset:
        return story_subjects(story, self.hot, self.vocab)

    def allows(self, story: dict, section_counts: dict[str, int], edition_cap: int) -> bool:
        if headline_key(story) in self.superseded:
            return False
        for anchor in headline_anchors(story, self.vocab):
            if section_counts.get("@" + anchor, 0) >= TOPIC_MAX_PER_SECTION:
                return False
        for ent in self.subjects(story):
            if section_counts.get(ent, 0) >= TOPIC_MAX_PER_SECTION:
                return False
            if self.edition.get(ent, 0) >= edition_cap:
                return False
        ents = story_entities(story, self.vocab)
        for other in section_counts.get("__ents", []):
            if len(ents & other) >= TOPIC_SHARED_ENTITIES:
                return False
        words = headline_words(story)
        figs = headline_figures(story)
        for other in section_counts.get("__words", []):
            if len(words & other) >= TOPIC_SHARED_HEADLINE_WORDS:
                return False
        # Editor (Dec 18): two headlines in the same section sharing a distinctive 3+ digit
        # non-year figure (e.g. "$948") plus at least 2 content words are the same story
        # (caught Billboard + Rolling Stone Beyoncé $948 Collector's Boxes pair in Music).
        if figs:
            for other_figs, other_words in section_counts.get("__figs", []):
                if (figs & other_figs) and len(words & other_words) >= 2:
                    return False
        return True

    def take(self, story: dict, section_counts: dict[str, int]) -> None:
        for anchor in headline_anchors(story, self.vocab):
            section_counts["@" + anchor] = section_counts.get("@" + anchor, 0) + 1
        for ent in self.subjects(story):
            section_counts[ent] = section_counts.get(ent, 0) + 1
            self.edition[ent] = self.edition.get(ent, 0) + 1
        words = headline_words(story)
        section_counts.setdefault("__ents", []).append(story_entities(story, self.vocab))
        section_counts.setdefault("__words", []).append(words)
        figs = headline_figures(story)
        if figs:
            section_counts.setdefault("__figs", []).append((figs, words))


def story_key(story: dict) -> str:
    url = (story.get("url") or "").strip().rstrip("/").lower()
    if url:
        return "u:" + url
    return "h:" + re.sub(r"\W+", " ", (story.get("headline") or "").lower()).strip()


# Editor (Jan 1, 2027): general-interest lists in Movies and consumer
# entertainment lists/music recaps in Media (the media-business section).
# Demoted, not dropped, so they remain available if a section is short.
MOVIES_GENERAL_LIST_RE = re.compile(
    r"^\d+\s+(?:(?:wonderful|favorite|favourite|inspiring|great|joyful|delightful)\s+)?things\s+(?:from|of|that)\b",
    re.I,
)
MOVIES_FILM_TERM_RE = re.compile(r"\b(movies?|films?|cinema|documentar\w*|horror|box office)\b", re.I)
MEDIA_GAME_LIST_RE = re.compile(
    r"^(?:the\s+)?\d+\s+(?:best\s+|favorite\s+|favourite\s+|great\s+)?video ?games?\b"
    r"|\b(?:best|favorite|favourite|top)\s+(?:\d+\s+)?video ?games?\b"
    r"|\bvideo ?games?\s+(?:that|we|of the year)\b",
    re.I,
)
MEDIA_BUSINESS_RE = re.compile(
    r"\b(business\w*|industry|industries|stocks?|shares|ratings|viewers|viewership|deals?|acquir\w*|acquisition"
    r"|merger|ceo|exec\w*|sells?|buys?|sold|revenue|earnings|billion\w*|million\w*|rights|lawsuit|layoffs?"
    r"|record labels?|sales|gross\w*|union|bankrupt\w*)\b",
    re.I,
)


def off_topic_entertainment(story: dict, section: str) -> bool:
    head = story.get("headline") or ""
    url = story.get("url") or ""
    if section == "movies":
        return bool(MOVIES_GENERAL_LIST_RE.search(head) and not MOVIES_FILM_TERM_RE.search(head))
    if section == "media":
        if MEDIA_GAME_LIST_RE.search(head):
            return True
        if re.search(r"variety\.com/\d{4}/music/", url) and not MEDIA_BUSINESS_RE.search(head):
            return True
    return False


def collect_candidates(feed: dict, items: list[dict]) -> list[dict]:
    prefer = feed.get("prefer")
    ai_only = bool(feed.get("ai_only"))
    chosen = []
    for item in items:
        story = {
            "headline": item["headline"],
            "summary": item["summary"],
            "source": feed["source"],
            "url": item["url"],
            "published": item.get("published") or "",
            "origin": item.get("origin") or "",
            "categories": item.get("categories") or [],
        }
        if prefer and not url_matches(story["url"], prefer):
            # Variety's film feed also publishes film lists under /lists/.
            film_list = (
                feed.get("section") == "movies" and feed.get("source") == "Variety"
                and re.search(r"variety\.com/lists/", story["url"])
                and MOVIES_FILM_TERM_RE.search(story["headline"])
            )
            if not film_list:
                continue
        if ai_only and not looks_like_ai(story):
            continue
        if feed.get("category") and feed["category"] not in story["categories"]:
            continue
        if off_rules(story, feed["section"]):
            continue
        chosen.append(story)
    if prefer and len(chosen) < 2:
        # If path filters were too strict, fall back to unfiltered items
        # except for AI, which must stay on-topic.
        if not ai_only:
            for item in items:
                story = {
                    "headline": item["headline"],
                    "summary": item["summary"],
                    "source": feed["source"],
                    "url": item["url"],
                    "published": item.get("published") or "",
                    "origin": item.get("origin") or "",
                    "categories": item.get("categories") or [],
                }
                if off_rules(story, feed["section"]):
                    continue
                if story_key(story) not in {story_key(s) for s in chosen}:
                    chosen.append(story)
    return chosen


def pick_section(
    candidates: list[dict],
    previous: list[dict],
    verified: set[str],
    failed: set[str],
    used: set[str] | None = None,
    section_id: str = "",
    used_words: list[frozenset] | None = None,
    topics: "TopicBudget | None" = None,
) -> list[dict]:
    ranked = sorted(candidates, key=lambda s: s.get("published") or "", reverse=True)
    used = used if used is not None else set()
    used_words = used_words if used_words is not None else []
    seen_words: list[frozenset] = []
    seen: set[str] = set()
    picked: list[dict] = []
    per_source: dict[str, int] = {}
    cap = [MAX_PER_SOURCE]
    sec_topics: dict[str, int] = {}
    topic_cap = [TOPIC_MAX_PER_EDITION]

    def consider(story: dict, already_verified: bool) -> None:
        if len(picked) >= MAX_PER_SECTION:
            return
        key = story_key(story)
        hkey = headline_key(story)
        if not key or key in seen or key in used or hkey in seen or hkey in used:
            return
        words = dedup_tokens(story, section_id)
        if any(near_duplicate(words, w) for w in seen_words + used_words):
            return
        if per_source.get(story.get("source") or "", 0) >= cap[0]:
            return
        if off_rules(story, section_id):
            return
        if topics is not None and not topics.allows(story, sec_topics, topic_cap[0]):
            return
        url = (story.get("url") or "").strip()
        if url:
            if url in failed:
                return
            if not already_verified and url not in verified:
                return
        clean = {
            "headline": story["headline"],
            "summary": story.get("summary") or "",
            "source": story.get("source") or "",
            "url": url,
        }
        if not clean["headline"]:
            return
        seen.add(key)
        seen.add(hkey)
        seen_words.append(words)
        per_source[clean["source"]] = per_source.get(clean["source"], 0) + 1
        if topics is not None:
            topics.take(story, sec_topics)
        picked.append(clean)

    # Editor (Nov 21): fresh stories first (capped, then cap lifted), and only
    # then older ones, so a slow feed's two-day-old item cannot hold a slot.
    if section_id == "sports":
        ranked = sorted(candidates, key=section_rank_key("sports"))
    fresh = [s for s in ranked if not is_stale(s)]
    stale = [s for s in ranked if is_stale(s)]
    if section_id == "music":
        # Editor (Nov 25): evergreen retrospective lists rank after real news.
        evergreen = [s for s in fresh if MUSIC_EVERGREEN_RE.search(s.get("headline") or "")]
        fresh = [s for s in fresh if s not in evergreen]
        stale = stale + evergreen
    if section_id == "media":
        # Editor (Dec 6): politics-tagged items (Deadline) rank after media-business ones.
        political = [s for s in fresh + stale if any(MEDIA_DEMOTE_CATEGORY_RE.search(c) for c in s.get("categories") or [])]
        fresh = [s for s in fresh if s not in political]
        stale = [s for s in stale if s not in political] + political
    if section_id in ("media", "movies"):
        general = [s for s in fresh + stale if off_topic_entertainment(s, section_id)]
        fresh = [s for s in fresh if s not in general]
        stale = [s for s in stale if s not in general] + general
    if section_id == "news":
        # Editor (Dec 14): "WATCH:" video clips (mostly soft ABC features: viral
        # moments, premieres, makeovers) rank after written news (demoted, not dropped).
        clips = [s for s in fresh + stale if NEWS_CLIP_RE.search(s.get("headline") or "")]
        fresh = [s for s in fresh if s not in clips]
        stale = [s for s in stale if s not in clips] + clips
    if section_id == "economy":
        off_topic = [s for s in fresh + stale if not ECON_TERMS_RE.search(f"{s.get('headline') or ''} {s.get('summary') or ''}")]
        fresh = [s for s in fresh if s not in off_topic]
        stale = [s for s in stale if s not in off_topic] + off_topic
    passes = ((fresh, False), (fresh, True), (stale, False), (stale, True))
    if section_id == "sports":
        # Editor (Nov 23): games (results, previews, stakes, on-field news) from
        # the last 36h, then older games, and only then off-field / minor sports.
        # Within each tier the per-source cap is 2, then 3, so real results
        # are not crowded out by previews just because one wire has most of them.
        passes = []
        for tier in (0, 1, 2):
            group = [s for s in fresh if sports_tier(s) == tier]
            passes += [(group, MAX_PER_SOURCE), (group, MAX_PER_SOURCE + 1)]
        main_s = [s for s in stale if sports_tier(s) < 3]
        off = [s for s in fresh + stale if sports_tier(s) >= 3]
        passes += [(main_s, MAX_PER_SOURCE), (main_s, True), (off, MAX_PER_SOURCE), (off, True)]
    for pool, lifted in passes:
        if lifted is True or lifted is False:
            cap[0] = MAX_PER_SECTION if lifted else MAX_PER_SOURCE
        else:
            cap[0] = lifted
        for story in pool:
            url = (story.get("url") or "").strip()
            if url and url in verified:
                consider(story, True)
    # If we don't have enough, fill from previous verified/unverified-ok previous stories
    if len(picked) < MIN_FRESH:
        for story in previous:
            consider(story, True)
    # Editor (Nov 23): only if the section is still short, let a hot subject
    # past its edition cap (still at most one per section; superseded stays out).
    if len(picked) < MAX_PER_SECTION and topics is not None:
        topic_cap[0] = 10**6
        for pool in (fresh, stale):
            cap[0] = MAX_PER_SECTION
            for story in pool:
                url = (story.get("url") or "").strip()
                if url and url in verified:
                    consider(story, True)
    picked = picked[:MAX_PER_SECTION]
    used.update(story_key(s) for s in picked)
    used.update(headline_key(s) for s in picked)
    used_words.extend(dedup_tokens(s, section_id) for s in picked)
    return picked


def build_sections(day: dict, by_section: dict[str, list[dict]], verified: set[str], failed: set[str]) -> list[dict]:
    sections = []
    posts = existing_posts(day)
    used: set[str] = set()  # Editor: no story appears in two sections
    used_words: list[frozenset] = []
    pool = [st for sec in STORY_SECTIONS for st in (by_section.get(sec) or []) + existing_stories(day, sec)]
    vocab = lowercase_vocab(pool)
    EVENT_VOCAB.clear()
    EVENT_VOCAB.update(vocab)
    hot = hot_subjects(pool, vocab)
    topics = TopicBudget(hot, superseded_keys(pool, hot, vocab), vocab)
    if hot:
        print("Hot subjects (capped): " + ", ".join(sorted(hot)))
    for sec_id in SECTION_ORDER:
        if sec_id == "x":
            if posts:
                sections.append({"id": "x", "title": "On X", "stories": [], "posts": posts})
            continue
        previous = existing_stories(day, sec_id)
        stories = pick_section(
            by_section.get(sec_id) or [], previous, verified, failed, used, sec_id, used_words, topics
        )
        if not stories:
            continue
        sections.append({"id": sec_id, "title": SECTION_TITLES[sec_id], "stories": stories})
    return sections


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Refresh The Schwartz Spot news sections from RSS.")
    parser.add_argument("--date", help="Edition date YYYY-MM-DD (default: today in Eastern time)")
    parser.add_argument("--dry-run", action="store_true", help="Print planned stories without writing files")
    parser.add_argument("--skip-verify", action="store_true", help="Do not HEAD/GET article URLs (not for publishing)")
    args = parser.parse_args(argv)

    date = args.date or today_et()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        fail("date must be YYYY-MM-DD")

    dest = DATA / f"{date}.json"
    day = load_day(dest)
    day["date"] = date

    # Fetch each unique feed URL once
    unique_urls = []
    seen_urls = set()
    for feed in FEEDS:
        if feed["url"] not in seen_urls:
            unique_urls.append(feed["url"])
            seen_urls.add(feed["url"])

    parsed: dict[str, list[dict]] = {}
    for url in unique_urls:
        try:
            payload = fetch_bytes(url)
            items = parse_feed(payload)
            parsed[url] = items
            print(f"  feed ok  {len(items):3}  {url}")
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            parsed[url] = []
            print(f"  feed FAIL {url}  ({exc})", file=sys.stderr)

    by_section: dict[str, list[dict]] = {s: [] for s in STORY_SECTIONS}
    for feed in FEEDS:
        items = parsed.get(feed["url"]) or []
        for story in collect_candidates(feed, items):
            by_section[feed["section"]].append(story)

    # Verify article links for the first N unique URLs per section
    to_check: list[str] = []
    seen_check = set()
    if not args.skip_verify:
        for sec_id in STORY_SECTIONS:
            # Editor: check the newest few per source (not just the newest 12
            # overall) so one busy feed cannot crowd out the others.
            per_src: dict[str, int] = {}
            ranked = sorted(by_section[sec_id], key=section_rank_key(sec_id))
            # Editor (Dec 25): check 6 newest links per source (8 for Sports) so
            # deduplication/superseded stories at the top of a 3-source section like
            # Movies cannot starve it down to 4 stories (happened 16:41 & 22:11 Dec 25).
            limit = 8 if sec_id == "sports" else 6
            for story in ranked:
                url = story.get("url") or ""
                src = story.get("source") or ""
                if not url or url in seen_check or per_src.get(src, 0) >= limit:
                    continue
                seen_check.add(url)
                to_check.append(url)
                per_src[src] = per_src.get(src, 0) + 1

    verified: set[str] = set()
    failed: set[str] = set()
    if args.skip_verify:
        verified = {s.get("url") or "" for stories in by_section.values() for s in stories if s.get("url")}
        verified.discard("")
    else:
        print(f"Verifying {len(to_check)} article URLs…")
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = {pool.submit(verify_url, url): url for url in to_check}
            for fut in as_completed(futs):
                url = futs[fut]
                ok = False
                try:
                    ok = fut.result()
                except Exception:
                    ok = False
                if ok:
                    verified.add(url)
                else:
                    failed.add(url)
        print(f"  verified {len(verified)}, failed {len(failed)}")

    sections = build_sections(day, by_section, verified, failed)
    if not sections:
        fail("no sections could be built; refusing to write an empty edition")

    out = {
        "date": date,
        "updatedAt": now_et_iso(),
        "sections": sections,
    }

    counts = []
    for sec in sections:
        n_stories = len(sec.get("stories") or [])
        n_posts = len(sec.get("posts") or [])
        if n_posts:
            counts.append(f"{sec['id']}={n_posts} posts")
        else:
            counts.append(f"{sec['id']}={n_stories}")
        if not args.dry_run:
            continue
        if sec.get("stories"):
            print(f"\n[{sec['title']}]")
            for story in sec["stories"]:
                print(f"  - {story['headline']} ({story['source']})")
                print(f"    {story['url']}")

    print("Counts: " + ", ".join(counts))
    print(f"updatedAt {out['updatedAt']}")

    if args.dry_run:
        print("Dry run: no files written")
        return

    DATA.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n")

    sys.path.insert(0, str(ROOT / "scripts"))
    import add_day as add_day_mod

    add_day_mod.main([str(dest)])
    print(f"Wrote {dest.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
