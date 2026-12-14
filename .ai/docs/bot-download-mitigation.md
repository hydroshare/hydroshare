# HydroShare: Mitigating Bulk Bot Downloads

## Problem

HydroShare is seeing bursts of automated bulk downloads of public files. During a recent burst:

- Requests came from **thousands of rotating IPs**, so IP-based blocking and rate limiting are ineffective.
- The actor appeared to have a **precompiled list of public file URLs**. It downloaded individual files (not bags) without browsing landing pages.
- Requests targeted `/resource/<id>/data/contents/<path>/`, which redirects to the `django_irods` download endpoint (`rest_download`, implemented in `django_s3/views.py`), which in turn 302-redirects to a presigned storage URL.
- **Cost impact:** roughly $1,300 in egress so far this month, plus increased Cloud Run spend while the web service sat at its max-instance cap (30). There is also a secondary storage cost: GCS Autoclass keeps frequently-hit public objects in a hotter (more expensive) storage class, even though the only access is bot traffic.
- **UX impact:** the web service was saturated during the burst, degrading the site for everyone.

### Constraints

1. **Anonymous access to public data must keep working.** That includes responsible AI agents acting on behalf of users (cloud chat agents, code-assist agents, notebooks/scripts), even when they have no HydroShare account.
2. `/resource/<id>/data/contents/<path>/` is the **canonical public file URI**. It is published in `resourcemap.xml` (shipped in every BagIt bag and used for aggregation maps) and follows DataONE URL conventions. Notebooks, tutorials, harvesters, and integrations hard-code these URLs. Gating this path behind a CAPTCHA or login breaks every non-browser client. DOIs resolve to landing pages, so formal citations still resolve, but machine-actionable file access does not.
3. **Authenticated users get unlimited access for now.** Signup already requires a CAPTCHA and email verification, so bulk account farming is not a current concern.

### Relevant facts about the current system

- Downloads call `authorize(...)`, which allows anonymous access to public resources. They then return a 302 to a presigned URL, so the Django app does not stream file bytes. (The presigned URL resolves to `s3.<domain>`, which the load balancer routes to the `hs_s3_proxy` Cloud Run service, so file bytes do pass through Cloud Run, just not Django.) The app does know the user, the file, and its size **before** issuing the redirect, which makes that the natural enforcement point. The existing `django_s3` `download()` view already fetches the file size (`istorage.size(...)`, passed to the `pre_download_file` signal), so byte accounting adds no extra lookup.
- There is no rate limiting today: no DRF throttling and no `django-ratelimit`. The `RobotFilter` middleware only tags requests for logging.
- Download views (`file_download_url_mapper`, `rest_download`) are DRF views. With OIDC enabled they accept: session cookies; Basic auth (validated against Keycloak with a password grant via `BasicOIDCAuthentication`, then DRF's local-password `BasicAuthentication`); bearer tokens issued by HydroShare (django-oauth-toolkit); and Keycloak bearer tokens (`mozilla_django_oidc` `OIDCAuthentication`). Knox is installed but not in the default authentication classes, so it doesn't apply to downloads. Invalid Basic or bearer credentials get a `401`; an invalid session cookie falls back to anonymous.
- Redis is available.
- The web Cloud Run service uses `INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER`, so all traffic passes through the external HTTPS load balancer. A Cloud Armor security policy (`google_compute_security_policy.lb` in `loadbalancer.tf`) is already attached to the `web`, `companion`, `discover`, and `s3proxy` backends, with a China geo-block, a fake-Baidu-referer block, and default allow. The `media.<domain>` backend bucket has no Cloud Armor policy.
- Load balancer request logging is enabled at 100% sampling. This is the data source for sizing the limits below.

## Options explored

| Option | Verdict | Why |
|---|---|---|
| **Cloud Armor per-IP rate limiting / bans** | Dismissed as the primary control; used as a complementary layer | IPs rotate across thousands of addresses, so per-IP limits alone don't bind the attacker, and they risk hitting shared-IP legitimate users (campuses, NAT). A generous per-IP limit is still useful alongside the global budgets to catch heavy single-IP downloaders cheaply (see [Recommendation §2](#2-per-ip-limit-cloud-armor)). |
| **Cloud Armor limits keyed on User-Agent or other headers** | Dismissed | Headers are client-controlled; a bot rotating IPs can rotate User-Agents just as easily. Cloud Armor also can't *validate* a header value (e.g. an API key), so random values just create fresh buckets. |
| **Cloud Armor limits keyed on TLS fingerprint (JA3/JA4)** | Not primary; possible emergency tool | Survives IP rotation if the bot fleet uses one client stack. But all `python-requests`/`httpx` users share fingerprints, so legitimate scripts and agents would share a bucket with the attacker. |
| **IP / country / referrer block rules** (current stopgap) | Keep as-is, not a strategy | Already in place as rules in the existing Cloud Armor policy (China geo-block, fake Baidu referer). Whack-a-mole, labor-intensive, and blocked IPs may later belong to legitimate users. |
| **Cloud Armor global cap on download paths** (`enforce_on_key = ALL`) | Dismissed as a standing control; break-glass only | With the app-side anonymous budgets in place, egress is already capped and request floods get a cheap `429` from the request budget, so the cap adds little. Its cost is real: Cloud Armor can't validate credentials, so it would throttle authenticated users during an attack. Exempting requests with auth headers is trivially spoofable. Keep it as a manually applied lever only if `429` traffic alone ever saturates Cloud Run. |
| **Request-count throttling on the download endpoint** (stopgap discussed in meeting) | Refined in recommendation | As proposed, it applied to all users and counted only requests. The recommendation keeps a request budget but applies it only to anonymous traffic (authenticated users are unaffected), and adds a byte budget so attackers who slow down to stay under the request limit are still bounded on egress. |
| **Meeting proposal: CAPTCHA on UI downloads + require authentication for API/programmatic downloads** | Dismissed | Blocks anonymous AI agents and every non-browser client from public data. It also effectively breaks the canonical file URIs for machine use (constraint 2). |
| **reCAPTCHA / bot management at the load balancer (Cloud Armor redirect-to-challenge)** | Dismissed | Challenges only work for interactive browsers; API clients and agents receive an HTML redirect they can't solve. Cloud Armor bot *scores* only exist when the request carries a reCAPTCHA token, which non-browser clients never have, so there is no "score-only, no-challenge" mode for them. Detection is also opaque and could challenge legitimate users and crawlers site-wide. |
| **Optional API keys** (heavy limits without key, "human" rates with key) | Dismissed | Any friction strong enough to stop key farming is equivalent to account signup, which already has CAPTCHA + email verification. Keys would just be accounts under another name, with an extra system to build and support. Existing accounts already serve this role. |
| **Allowlist published IP ranges of AI providers** | Dismissed | Few providers publish ranges, coverage is inconsistent, and code-assist agents (Copilot, Claude Code, Cursor, notebooks) run from users' own machines and networks, so they could never be covered. It would also split policy between Cloud Armor and the app. |
| **Web Bot Auth (signed agent requests, IETF draft)** | Deferred | Low adoption today. The IETF working group has one adopted draft and has missed its 2026 milestones; ChatGPT's agent signs requests, other major agents unverified (see [Emerging standards](#emerging-standards)). Revisit if major agents adopt it; it could then grant signed agents their own budget. |
| **Per-account budgets / age-based reputation** | Not needed now | Authenticated users get unlimited access. Signup already has CAPTCHA + email verification. Revisit if account farming appears. |
| **Personal access tokens** | Out of scope | Agents can already use existing credentials (Basic, OAuth2 or Keycloak bearer tokens). Tokens would be a usability/security nicety, not a mitigation. |
| **Cloud CDN for public files** | Out of scope for mitigation | Reduces cost per byte (estimated 10–30% realistically) but doesn't limit abuse. Most resource files are infrequently accessed, so cache hit rates would be low. Still worth considering separately for static assets. Caution: a caching rule Zenodo added hastily against bots cached session cookies and exposed ~3,000 user sessions ([incident](https://blog.zenodo.org/2026/05/21/2026-05-21-session-incident/)). |

## Cloud Armor (WAF) built-ins

COAR's [WAF strategy](https://dealing-with-bots.coar-repositories.org/strategies/waf/) recommends a web application firewall that blocks known bad bots by User-Agent "or other characteristics", using pattern matching and behavioural analysis, with block / challenge / log actions (its examples are Anubis, go-away, and Cloudflare). Cloud Armor is that WAF for HydroShare and is already in front of every Cloud Run backend. None of its built-ins reliably identifies an unidentified, non-browser downloader on rotating IPs, so it complements rather than replaces the app-level budgets.

| Feature | Tier | Useful against this attack? |
|---|---|---|
| **Custom rules** on `origin.region_code` (already used), `origin.asn`, User-Agent, headers, path | Standard (current) | **Yes, as targeted incident rules.** If an attack concentrates in a few cloud/hosting ASNs, an ASN rule stops it (the "block Alibaba Cloud" approach from the GLAM-E report). Still whack-a-mole. |
| **TLS fingerprint matching** (JA3/JA4) | Standard | **Yes, as an emergency rule** against a distinctive attacker client stack. Common HTTP libraries share fingerprints, so verify before blocking. |
| **Per-IP rate limiting** | Standard | Already in the recommendation ([§2](#2-per-ip-limit-cloud-armor)). |
| **Preview mode** | Standard | Logs what a rule would match without enforcing; use it to test any rule above against real traffic first. |
| **Preconfigured WAF rules** (OWASP CRS, incl. `scannerdetection`) | Standard | **No.** These target exploit attempts and vulnerability scanners, not scraping. |
| **Threat-intelligence IP lists** (known-malicious IPs, Tor exits, public-cloud ranges, VPN providers, anonymous proxies, search-engine crawlers) | Enterprise (paid) | **Possibly.** Would catch a large share if the rotating IPs were cloud/VPN/proxy addresses; won't catch residential-proxy botnets. |
| **Adaptive Protection** (ML anomaly detection, suggested rules) | Enterprise (paid) | Could flag bursts like the recent one and propose a signature rule. Detection and alerting, not automatic blocking. |

**Tag, don't block, for broad lists.** Blocking public-cloud ranges outright would also block cloud-hosted agents and researchers, including CUAHSI JupyterHub (on GCP), Colab, and hosted AI agents. If threat-intel lists are adopted, prefer a Cloud Armor rule that allows the request but adds a header (e.g. `X-HS-Traffic-Class: public-cloud`); the app then charges tagged anonymous traffic to a separate, smaller anonymous budget. A bot farm on cloud/proxy IPs then exhausts its own budget without draining the main one. This is safe because the web service only accepts traffic via the load balancer, provided the rule strips or overwrites any client-supplied copy of the header.

**Decide with data.** Whether these features are worth adding (and whether Enterprise is worth paying for) depends on what the last attack looked like in the load balancer logs; see open question 9.

## How peer repositories handle this

Researched 2026-11-30 for each repository listed with anonymous API reads in the peer comparison report (`261109_hydroshare_among_peers.html`), plus Dryad. Sources: public docs, open-source code where available, and a small number of anonymous probe requests (status codes and headers only; ranged requests of ≤1 KB for file downloads).

### Summary

**No peer has solved rotating-IP bulk downloading.** Almost all limits are keyed per client (IP, or User-Agent + IP), which Zenodo itself says is "no longer sufficient" against bots that rotate IPs and User-Agents. None uses a global anonymous budget like the one recommended here, so that approach is novel among this group. The common pattern is instead to keep single-file anonymous access open, gate the expensive paths, put challenges on browser-facing pages only, and shift bulk egress elsewhere.

### Per repository

| Repository | Anonymous file downloads? | What they do | Evidence |
|---|---|---|---|
| **Zenodo** | Yes, no token, no challenge | Flask-Limiter keyed on **User-Agent + IP**: guests ~133/min and 8,000/h (docs still say 60/min), shared across API, file, and HTML requests; search and OAI-PMH 30/min for everyone. nginx gives self-identified crawlers a stricter bucket keyed on User-Agent alone (shared by every client sending that UA). Staff block misbehaving clients manually "on an almost daily basis". Now **testing selective proof-of-work challenges**. Publishes an `llms.txt` telling agents to use dumps/OAI-PMH, send a constant descriptive UA, not rotate IPs/UAs, make one request at a time, and honor `Retry-After`. No file-specific limit; no bulk route for file contents (metadata dumps only). | Code: [zenodo-rdm `invenio.cfg`](https://github.com/zenodo/zenodo-rdm/blob/master/invenio.cfg) (`RATELIMIT_GUEST_USER = "8000 per hour;133 per minute"`, `RATELIMIT_PER_ENDPOINT`), [invenio-app `limiter.py`](https://github.com/inveniosoftware/invenio-app/blob/master/invenio_app/limiter.py) (key = `str(request.user_agent) + request.remote_addr`), [nginx config](https://github.com/zenodo/zenodo-rdm/blob/master/docker/nginx/conf.d/default.conf). Live: `x-ratelimit-limit: 133` decrementing across file, API, and HTML requests; separate counter for a different UA from the same IP. Docs: [rate limiting](https://developers.zenodo.org/#rate-limiting). Blog: [search limits (Nov 2025)](https://blog.zenodo.org/2025/11/25/2025-11-14-search-api-updates/), [~180 req/s from bots and AI harvesters (Jan 2026)](https://blog.zenodo.org/2026/01/28/2026-01-28-improvements-and-support-expectations/), [PoW testing (Sep 2026)](https://blog.zenodo.org/2026/09/15/2026-09-15-stability-and-performance-updates/). |
| **Dryad** | Web: yes, with per-IP quotas. API: **token required** | Rack::Attack (Redis-backed), all keyed **per IP**: files 100/h, 500/day, 3,000/30 days; zips 20/h, 100/day, 500/30 days; all requests 240/min; anonymous API 30/min vs 240/min when an `Authorization` header is present. 429 with `RateLimit-*` headers, no `Retry-After`. **Anubis** proof-of-work in front of the app (weighted against cloud ASNs and some countries). **AWS WAF CAPTCHA** on full-dataset zip downloads. Fail2Ban-style month-long bans for scanners and hand-picked IP prefixes hitting `/downloads`. Operator-editable files of blocked User-Agent regexes and IP prefixes on download routes. Exceptions handled by manually safelisting individual researchers' IPs. | Code: `config/initializers/rack_attack.rb` (comment: *"We don't want a user to simply download everything in Dryad. That costs us too much in bandwidth charges!"*), `stash_api/files_controller.rb` (`require_api_user` on `download`), `stash_engine/downloads_controller.rb` (`check_user_agent`, `check_ip`), `public/anubis/datadryad.botPolicies.yaml`. Docs: [datadryad.org/api](https://datadryad.org/api) ("Anonymous users … are not allowed to download data files"). |
| **Figshare** | Yes | **No automatic rate limiting** (docs recommend ≤1 req/s and reserve the right to throttle or block). **AWS WAF JavaScript challenge on the figshare.com website** (even `robots.txt` is challenged). The API host and the `ndownloader` host are not challenged. Downloads 302 to S3 presigned URLs that **expire after 10 seconds**, so file bytes come from S3, not app servers. | Docs: [docs.figshare.com](https://docs.figshare.com/) ("We do not have automatic rate limiting in place"). Live: figshare.com returns `202` + `x-amzn-waf-action: challenge` to curl regardless of UA; `ndownloader.figshare.com` returns `302` to S3 with `X-Amz-Expires=10`; no rate-limit headers anywhere. |
| **PANGAEA** | Single files yes; **whole-dataset zip requires login** | No published numeric limits. Terms §5.5 reserve the right to throttle or disconnect requests "significantly beyond the average" and mass downloads for duplication. Large binaries staged from tape: `503` + `Retry-After`. Their official client caps itself at 5 concurrent downloads and backs off on 429/503. Bulk metadata via OAI-PMH. No AI-specific `robots.txt` rules, no `llms.txt`. | [Terms](https://www.pangaea.de/about/terms.php), [data access wiki](https://wiki.pangaea.de/wiki/Data_Access_and_Reuse). Code: [pangaeapy](https://github.com/pangaea-data-publisher/pangaeapy) `utils/retry.py`, `pandataharvester.py` (`asyncio.Semaphore(5)`, 429 "Too many connections" handling). Live: `allfiles.zip` returns `401` with `WWW-Authenticate: Bearer`; tape-staged file returns `503`, `retry-after: 2`. |
| **NOAA NCEI** | Yes | No visible limits or rate-limit headers on the Access Data Service or the `/data/` file tree. Older CDO API requires a free emailed token: 5 req/s and 10,000/day. `robots.txt` disallows `/data*` (advisory). Main defense is structural: **bulk users are directed to NODD cloud mirrors** (AWS, Google, Azure), where the cloud provider serves the egress; NOAA reports a 50% reduction in load on its access system for radar orders. | Docs: [CDO web services](https://www.ncei.noaa.gov/cdo-web/webservices/v2), [NODD](https://www.noaa.gov/nodd/about). Live: anonymous `206` from both `ncei.noaa.gov/data/...` and the `noaa-ghcn-pds` S3 mirror; CDO without token returns `400 "Token parameter is required."` |
| **BCO-DMO (ERDDAP)** | Yes | ERDDAP's built-in **per-IP concurrency** metering: default 15 requests in flight per IP (extras get 429 "Please make just one request at a time"), 2 actively processed (others queue up to 120 s). Manual IP/subnet blocklist (403). 1 s delay before every error response to slow failing scripts. Memory-based load shedding (503). **No `Retry-After`.** No time-window quotas or user tiers. BCO-DMO adds nothing visible in front (Apache, no CDN/WAF, no `robots.txt`). | Code: [ERDDAP](https://github.com/ERDDAP/erddap) `Erddap.java` L590–665, `EDStatic.java` L303–321, L1745–1790, L3957–4036, L4088–4106. Docs: [server admin settings](https://erddap.github.io/docs/server-admin/datasets) (`ipAddressMaxRequests`, `ipAddressMaxRequestsActive`, `ipAddressUnlimited`, `requestBlacklist`, `slowDownTroubleMillis`). Note: client IP comes from `True-Client-IP` / last `X-Forwarded-For` entry; if the proxy doesn't set them, all clients collapse to one unlimited identity. |
| **ESS-DIVE** | Yes (docs say a token is required; not enforced) | Cloudflare in front of all hosts (`__cf_bm` bot-management cookie). No visible rate limits or rate-limit headers. DataONE Metacat (which serves the files) has no rate limiting in its code. Their MCP server makes tokens optional for public data and self-limits to 5 parallel requests, with no 429/`Retry-After` handling. Data host `robots.txt` is `Disallow: /` with a sitemap. | Docs: [llms.txt](https://docs.ess-dive.lbl.gov/llms.txt) ("ORCID login is required to use the API"). Code: [essdive-mcp](https://github.com/ess-dive/essdive-mcp) README ("Public dataset search and retrieval no longer require a token"), `main.py` (`asyncio.Semaphore(5)`); [NCEAS/metacat](https://github.com/NCEAS/metacat) (no throttling found). Live: anonymous search, metadata, and ranged `206` file download from Metacat `/object/`. |
| **CyVerse** | Yes, until blocked | HAProxy in front of the anonymous WebDAV endpoint: a static IP/CIDR blocklist plus a limit of >10 concurrent connections per IP. Blocked clients get a **307 redirect to a self-service "Unblock Me" page** where a Cloudflare Turnstile challenge temporarily allowlists their IP. The page states it exists "due to heavy botnet crawling activity" and that "normal users may occasionally be blocked". Scripted clients can't pass it. | Code: [cyverse/ds-playbooks `haproxy.cfg.j2`](https://github.com/cyverse/ds-playbooks) (`acl blocked src -f /etc/haproxy/block.lst`, `acl block-conn sc1_conn_cur gt 10`, `redirect code 307 location https://unblockme.cyverse.org/`). Live: our probe IP was redirected on the first request (so via the blocklist, not the concurrency rule), regardless of UA. |
| **DesignSafe** | Listings yes; downloads via a separate TACC zip service | No throttling, bot filtering, or CAPTCHA on data access in the portal code (reCAPTCHA only on the anonymous help-ticket form). Anonymous users list published data via a Tapis service account; downloads are handed to `designsafe-download01.tacc.utexas.edu` (limits there not visible). `robots.txt` blocks named AI crawlers (GPTBot, ClaudeBot, Bytespider, etc.), updated 2026-11-23. | Code: [DesignSafe-CI/portal](https://github.com/DesignSafe-CI/portal) `designsafe/apps/api/datafiles/views.py` L84–101, `operations/tapis_operations.py` L229–261. Live: anonymous listing `200`, no rate-limit or WAF headers. |

Not investigated: EDI (login required since July 2026), EarthScope (login for archive), NASA EOSDIS (Earthdata Login).

### Patterns

1. **Per-client limits are universal and don't stop rotating IPs.** Zenodo, Dryad, ERDDAP, and CyVerse all key on IP or UA + IP. Zenodo says publicly this is no longer sufficient. The GLAM-E Lab survey found the same pattern across cultural-heritage sites: swarms from "hundreds of thousands, or even millions, of different IP addresses", each individually well-behaved.
2. **Challenges go on browser-facing paths; APIs and download hosts stay open.** Figshare (WAF on the website only), Dryad (Anubis, CAPTCHA on zips), CyVerse (Turnstile unblock page), Zenodo ("selective" PoW, in testing). This is consistent with our constraint 1. CyVerse's self-service unblock page is the closest precedent for our browser escape hatch.
3. **Expensive paths are gated; single files usually aren't.** PANGAEA requires login for whole-dataset zips; Dryad puts a CAPTCHA and tighter quotas on zips and requires a token for API downloads.
4. **Egress is moved off the repository's bill.** NCEI pushes bulk users to NODD cloud mirrors; ERDDAP can redirect `/files/` to public S3; arXiv uses a requester-pays S3 bucket; Figshare and Dryad serve bytes from S3 presigned URLs (Figshare's expire in 10 s, so harvested links can't be replayed).
5. **Agents are told the rules, and identity buys quota.** Zenodo's `llms.txt` is the most concrete agent guidance. Several services give more quota for more identification (see [Polite pool precedents](#polite-pool-and-identification-precedents)).
6. **Few send `Retry-After`.** Dryad and ERDDAP return 429 without it; Zenodo, OpenAlex, Crossref, Wikimedia, and GitHub do send rate-limit headers.

### Broader landscape

- **COAR (Confederation of Open Access Repositories):** a [June 2025 survey](https://coar-repositories.org/news-updates/open-repositories-are-being-profoundly-impacted-by-ai-bots-and-other-crawlers-results-of-a-coar-survey/) found over 90% of 66 responding repositories face aggressive bots, usually more than weekly, and that effective measures "are impeding access … by other more welcome actors". Their [Dealing With Bots](https://dealing-with-bots.coar-repositories.org/) site (January 2026) concludes there is no silver bullet; its [strategies catalogue](https://dealing-with-bots.coar-repositories.org/strategies/) covers rate limiting (with 429) and proof-of-work ("perhaps as a last resort", since it can block legitimate bots) but doesn't address distributed/rotating-IP bots. COAR is **recruiting repositories for a pilot of emerging protections in October–November 2026**.
- **GLAM-E Lab, ["Are AI Bots Knocking Cultural Heritage Offline?"](https://www.glamelab.org/products/are-ai-bots-knocking-cultural-heritage-offline/) (June 2025):** 39 of 43 respondents saw traffic increases, mostly attributed to AI bots. `robots.txt` was ineffective; User-Agents were spoofed or rotated. Mitigations: IP/range/country/ASN blocking, abuse reports to cloud providers, Cloudflare (effective but with false positives and lock-in concerns). Login walls were widely considered and mostly rejected as contrary to mission.
- **[Anubis](https://github.com/TecharoHQ/anubis) (proof-of-work gateway):** used by Duke University Libraries' repository, Forschungszentrum Jülich, several other library and repository sites, Dryad, and many open-source projects (GNOME, kernel.org, Codeberg). It is default-allow: by default only `Mozilla|Opera` User-Agents are weighted toward a challenge, so `curl`/`python-requests` clients pass unless specific rules match. It therefore protects HTML pages but would **not** stop a URL-list downloader using a non-browser User-Agent; our app-level budgets cover that gap. Ships a good-bot allowlist verified by published IP ranges, and supports Redis/Valkey storage for multi-instance deployments.
- **Wikimedia:** reported in [April 2025](https://diff.wikimedia.org/2025/04/01/how-crawlers-impact-the-operations-of-the-wikimedia-projects/) that 65% of its most expensive (cache-miss) traffic came from bots, mostly scraping Commons media. In [March 2026](https://diff.wikimedia.org/2026/03/26/quo-vadis-crawlers-progress-and-whats-next-on-safeguarding-our-infrastructure/) it was blocking or throttling ~30% of automated requests and rolling out API rate limits under the rule "the stronger the provided identification, the higher the provided limit". Its [robot policy](https://wikitech.wikimedia.org/wiki/Robot_policy) limits **media downloads to ≤2 concurrent and ≤25 Mbps** per client — the closest precedent for a byte-rate limit on file downloads. [API tiers](https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits): unidentified clients 10/min; compliant UA or unauthenticated browser 200/min; established editors 2,000/min.

### Polite pool and identification precedents

| Service | Without identification | With identification |
|---|---|---|
| [Crossref](https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/) | 5 req/s DOI lookups, 1 req/s queries, 1 concurrent | `mailto` "polite pool": 10 req/s, 3 req/s, 3 concurrent; paid Metadata Plus: 150 req/s. Communicated via `x-rate-limit-*` and `x-api-pool` headers (verified live). |
| [OpenAlex](https://help.openalex.org/how-to-use-the-api/rate-limits-and-authentication) | 10 req/s per IP | Free API key (email verification required): 30 req/s and a $1/day usage budget. 429s carry `Retry-After` and a reason (`requests_per_second`, `daily_budget`). Replaced its earlier `mailto` polite pool with keys. |
| [NCBI E-utilities](https://ncbiinsights.ncbi.nlm.nih.gov/2017/11/02/new-api-keys-for-the-e-utilities/) | 3 req/s per IP | 10 req/s per API key |
| [arXiv](https://info.arxiv.org/help/api/tou.html) | 1 request per 3 s, single connection, across all of a user's machines | Bulk data via [requester-pays S3](https://info.arxiv.org/help/bulk_data_s3.html) |
| [Software Heritage](https://archive.softwareheritage.org/api/) | 120 req/h per IP | 1,200 req/h authenticated |
| [GitHub REST](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api) | 60 req/h per IP | 5,000 req/h authenticated |

All of these key anonymous limits per IP. They work for these services because their abuse is mostly from identifiable clients; they would not stop the rotating-IP pattern we saw, which is why our recommendation uses a global anonymous budget instead.

### Shifting egress cost

- **Requester pays (GCS):** the requester's billing project pays egress, but every request must be authenticated with a Google Cloud billing project ([docs](https://docs.cloud.google.com/storage/docs/requester-pays)). It cannot serve anonymous users, but could back an optional bulk lane for heavy harvesters (arXiv model).
- **Cloud open-data programs:** [AWS Open Data Sponsorship](https://aws.amazon.com/opendata/open-data-sponsorship-program/) covers storage and egress for accepted public, cloud-optimized datasets; [Google Cloud public datasets](https://cloud.google.com/datasets) hosts NOAA and others (who pays under Google's program is unverified). NCEI's use of these (NODD) is the clearest peer example of moving bulk egress off the repository.

### Emerging standards

- **[IETF Web Bot Auth](https://datatracker.ietf.org/wg/webbotauth/about/):** HTTP Message Signatures (RFC 9421) with a `Signature-Agent` header and a published key directory. One adopted working-group draft; the 2026 milestones for IESG submission have passed. In scope: crawlers and AI agents acting for users; HTTP APIs are out of scope. ChatGPT's agent signs requests ([OpenAI](https://help.openai.com/en/articles/11845367-chatgpt-agent-allowlisting)); Cloudflare and others verify signatures. Whether other major agents sign is unverified.
- **[IETF AI Preferences (aipref)](https://datatracker.ietf.org/wg/aipref/documents/)** and Cloudflare [Content Signals](https://contentsignals.org/): working-group drafts / conventions for declaring AI-use preferences in `robots.txt` or headers (`Content-Usage: train-ai=n`, `Content-Signal: ai-train=no`). Statements of preference only, not enforcement.

### Corrections to the peer comparison report

- **Zenodo:** production guest limit is 133/min (docs still say 60/min); search and OAI-PMH are 30/min.
- **Dryad:** anonymous **web** file downloads are allowed (with per-IP quotas); only **API** file downloads require a token.
- **ESS-DIVE:** confirmed that anonymous search, metadata, and file downloads work despite the docs saying ORCID login is required.

### Outcome of the peer research

| Idea from peers | Decision |
|---|---|
| Separate handling for zip/bag downloads (PANGAEA, Dryad gate them) | **Adopted, without gating.** Bags and zips stay anonymous (so anonymous `hsclient` and scripted downloads keep working) but are charged to the byte budget when a build is queued. See [Recommendation §1](#bags-and-ad-hoc-zips). |
| Per-IP layer (Dryad, Zenodo, ERDDAP, CyVerse) | **Adopted** as a generous Cloud Armor rule alongside the global budgets. See [Recommendation §2](#2-per-ip-limit-cloud-armor). |
| Very short presigned URL expiry (Figshare: 10 s) | **Adopted.** See [Recommendation §4](#4-supporting-changes-low-effort). |
| Agent-facing `llms.txt` (Zenodo) and rate-limit headers on all responses | **Adopted.** See [Recommendation §4](#4-supporting-changes-low-effort). |
| Bulk lane via cloud mirror or requester pays (NCEI, arXiv) | **Long-term option.** See [Long-term options](#long-term-options). |
| COAR bot-mitigation pilot | **Being looked into separately.** |

## Recommendation

Cap what **anonymous** downloads can cost, enforced primarily in the application at the point where the redirect is issued, with a generous per-IP limit at the load balancer as a complementary layer. Leave authenticated users unrestricted. No download type (files, bags, zips) requires a CAPTCHA or login in normal operation; in the UI, a CAPTCHA appears only when an anonymous budget is exhausted, as a way for people to keep downloading during an attack ([§3](#3-browser-escape-hatch-app-side)).

### 1. Anonymous download budgets (core change, app-side)

Authenticated requests (session, Basic, OAuth2 or Keycloak bearer tokens) are not limited. Anonymous requests are checked against two **shared, global budgets** in Redis (e.g. token buckets refilled over time). Because the budgets are global rather than per-client, IP rotation provides no advantage.

The two budgets protect against different things, and both apply; exhausting **either** one returns a `429`:

| Budget | Protects against | Checked | Cost of the check |
|---|---|---|---|
| **Request budget** (anonymous download requests per time window) | Request floods overwhelming Cloud Run, the main symptom of the attack | **First**, at the top of the request, before any DB authorization or storage calls | One Redis operation |
| **Byte budget** (anonymous bytes per time window) | Egress cost, including slow crawls that stay under the request budget but target large files | **Second**, just before issuing the 302 | One Redis increment, using the size `django_s3` `download()` already fetches via `istorage.size(...)` |

Request order for an anonymous download:

1. **Request budget:** if exhausted, return `429` immediately. During an attack, this is where almost all bot traffic is turned away, without touching the DB or storage.
2. Existing download work: authorization, path resolution, size fetch.
3. **Byte budget:** charge the file size; if exhausted, return `429` instead of the redirect.
4. Issue the 302 to the presigned URL.

Other details:

- **Charge once per file**, not per redirect hop (`/resource/.../data/contents/` → `django_irods` download).
- **`429` responses** include `Retry-After` and a message indicating that signing in removes the limit. Responsible agents and HTTP clients handle `429` + `Retry-After` correctly.
- **Size both budgets from the load balancer logs** so normal anonymous usage never reaches them; only bulk bursts should.
- **Determining "anonymous" early:** no session cookie and no `Authorization` header. Requests carrying credentials skip the early request-budget check, so a bot could add fake credentials to get past it. What happens next depends on the credential:
  - **Fake session cookie:** a session lookup, then the request is treated as anonymous and charged against both budgets.
  - **Fake Basic credentials:** a Keycloak password-grant call plus a local password-hash check, then `401`. No file is served, but each request costs Cloud Run CPU and a call to Keycloak (CUAHSI SSO, shared with other services), and bots using real usernames could trigger Keycloak brute-force lockouts on real accounts.
  - **Fake bearer token:** a Keycloak token-validation call, then `401`.

  The first version does not address fake credentials; such requests remain subject to the per-IP limit ([§2](#2-per-ip-limit-cloud-armor)) and Keycloak's brute-force protection. See [Optional follow-ups](#optional-follow-ups) for what to do if attackers switch to this.

**Trade-off:** during an active attack, anonymous users and agents share the degraded budgets. Today they are already degraded (the service saturated at its instance cap). This change turns that into a predictable, explicit `429` while capping cost, and authenticated users are unaffected.

#### Bags and ad-hoc zips

Bags and ad-hoc zips are handled by the same byte budget, but need special handling to be charged correctly, because they can queue background work instead of returning a redirect:

- **Ad-hoc zips** (folders, aggregations, `?zipped=true`): every request queues a new `create_temp_zip` Celery task writing a new `tmp/<uuid>.zip`, with no reuse. The response is a task ID, not a redirect.
- **Bags:** if the bag doesn't exist or the resource has changed since it was built, the request queues `create_bag_by_s3` and returns a task ID. Builds are de-duplicated per resource (`get_resource_bag_task`), and bags for published resources are pre-built by a periodic task, so repeated requests don't multiply work. A bot walking a list of public resources can still trigger one build per resource.

The gap: a byte budget charged only at redirect time misses builds that are queued but never downloaded, and the build itself costs worker time and storage operations.

Handling:

1. **Charge at queue time.** When an anonymous request queues a zip or bag build, charge the byte budget immediately with the estimated output size, summed from `ResourceFile._size` in the database (no storage calls). If the byte budget is exhausted, return `429` instead of queuing.
2. **Don't double-charge.** Record the charged output path (e.g. in Redis with a TTL) so the later download of that zip or bag isn't charged again.
3. **Existing bags** (already built and unchanged) are a normal redirect, charged at redirect time like any file.
4. **No gating.** Bags and zips stay available anonymously, so anonymous `hsclient` usage and scripted downloads keep working; they are simply bounded by the anonymous budgets like everything else. Authenticated users are unaffected.

Side note: built bags stay in storage until removed by the `remove_bags_depending_on_last_download` management command. Bot downloads refresh `bag_last_downloaded`, which keeps those bags from becoming eligible for cleanup, adding storage cost.

### 2. Per-IP limit (Cloud Armor)

A Cloud Armor rate-limiting rule on the download paths (`/resource/*/data/contents/*`, the `django_irods` download endpoints, and the bag/zip endpoints), keyed on client IP, with a generous threshold:

- **Purpose:** catch heavy single-IP downloaders cheaply, before they consume the shared anonymous budgets. It does not help against IP rotation; the global budgets handle that.
- **Why Cloud Armor:** requests are rejected at the load balancer without reaching Cloud Run, and it's Terraform only: one more rule in the existing `google_compute_security_policy.lb` in `loadbalancer.tf`, at a priority between the existing block rules and the default allow. No app code.
- **Skip the rule only for requests with a session cookie**, so signed-in browser users aren't throttled. Spoofing this is cheap to handle: a fake session cookie costs one session lookup, falls back to anonymous, and is charged against the global anonymous budgets.
- **Don't skip it for an `Authorization` header.** A fake header would bypass the rule and force a Keycloak call on every request (see [§1](#1-anonymous-download-budgets-core-change-app-side)). Requests with an `Authorization` header stay subject to the generous per-IP limit; legitimate scripted users (e.g. `hsclient`) rarely reach it.
- **Threshold:** generous enough for shared IPs (campuses, NAT); derive from load balancer logs.
- **Limits:** Cloud Armor counts requests, not bytes, and its rate-limit window is at most one hour (a `rate_based_ban` can ban for longer once exceeded). If logs later show single-IP heavy downloaders slipping under it, add per-IP daily byte quotas in the app (Redis), reading the client IP from the load balancer-appended `X-Forwarded-For` entry.

### 3. Browser escape hatch (app-side)

The anonymous budgets are designed to run out during an attack, so this is how people keep downloading while they are exhausted. When an anonymous budget is exhausted, browser users in the UI are asked to complete a CAPTCHA **per download**; a valid token lets that one download (file, bag, or zip) bypass the anonymous budgets. Normal operation never shows a CAPTCHA. Non-browser clients are unaffected by this mechanism; they receive the `429`.

- **Provider:** GCP's reCAPTCHA Enterprise, keeping it within the existing GCP project. Its score-based check is usually invisible to people, with an interactive challenge only for low scores.
- **Verification:** the token is verified server-side (reCAPTCHA Enterprise assessment) before the redirect is issued or the bag/zip build is queued. Tokens are single-use and short-lived, so one solved CAPTCHA unlocks exactly one download.
- **No separate CAPTCHA budget:** because each token covers a single download, the per-download cost of solving a CAPTCHA is what bounds bot use of this path; a separate budget isn't needed.

Front-end download handling needs to surface the `429` and the CAPTCHA flow cleanly. The meeting noted that error handling there may be missing today.

### 4. Supporting changes (low effort)

- **Very short presigned URL expiry** (on the order of seconds; Figshare uses 10 s) so harvested redirect targets can't be reused or shared. Clients follow the 302 immediately, and the canonical `/resource/<id>/data/contents/...` URL always issues a fresh one. Confirm how `hs_s3_proxy` handles expiry for long-running or resumed (range) downloads before choosing the value.
- **An agent-facing `llms.txt`, modeled on Zenodo's:** anonymous access is rate-limited; sign in (or use existing token/OAuth auth) for unrestricted programmatic access; send a descriptive, constant User-Agent; don't rotate IPs or User-Agents; make one request at a time; honor `429` and `Retry-After`; use metadata/OAI-PMH/sitemaps for discovery rather than crawling HTML.
- **Rate-limit headers on all anonymous download responses**, not just `429`s (e.g. `RateLimit-Limit`, `RateLimit-Remaining`, `RateLimit-Reset`), so well-behaved clients can pace themselves before hitting the limit.
- **Matching guidance** in `robots.txt` and the API docs.

### Resulting cost bound

- **Cloud Run load** from anonymous downloads is bounded by the request budget; rejected requests cost one Redis check each. Heavy single IPs are rejected earlier, at the load balancer.
- **Anonymous egress**, including bags and zips, is bounded by the byte budget:

$$\text{max anonymous egress per period} \approx \text{anonymous byte budget}$$

Authenticated usage remains unbounded but attributable to accounts, which can be revoked if abused.

## Optional follow-ups

### Bounding the cost of credential checks

**Trigger:** attackers add fake `Authorization` headers to get past the early anonymous check (see [§1](#1-anonymous-download-budgets-core-change-app-side)). Watch the `401` rate on download paths and Keycloak load; the incident playbook should include both.

Options, roughly in order of preference:

- **Validate Keycloak bearer tokens locally.** Keycloak access tokens are signed JWTs, so the app can verify them against Keycloak's published public keys. Fake tokens are rejected cheaply with no Keycloak call, and real ones are unaffected. Requires changing the current `mozilla_django_oidc` bearer authentication.
- **Cache successful Basic/bearer validations** in Redis, keyed on a hash of the credential (until token expiry for bearer tokens; longer for Basic), so legitimate scripts rarely need a fresh Keycloak call.
- **Failed-auth budget for Basic credentials only:** count failed validations in a global Redis budget; once it is exhausted, return `429` before calling Keycloak.

**Why it's not in the first version:** while the failed-auth budget is exhausted, legitimate users authenticating with credentials that aren't already cached (e.g. a first `hsclient` login) also get `429`, which conflicts with constraint 3. Browser users with a session and scripts with cached credentials are unaffected. The attack scenario is hypothetical; the last attack did not use credentials.

## Long-term options

- **Bulk lane for heavy harvesters** via a cloud open-data program (AWS Open Data, Google public datasets) or a requester-pays mirror, linked from `429` responses and `llms.txt` (NCEI/NODD and arXiv model). Not planned now: HydroShare's cloud costs are currently covered by Cloud Bank, and the goal of this work is to stay within that budget and keep the system sustainable if that funding changes. Worth revisiting if hosting funding changes or bulk demand grows.
- **COAR bot-mitigation pilot:** being looked into separately; a venue to share and test the global-budget design with peer repositories.

## Open questions

1. **Request budget size and refill rate:** derive from load balancer logs of normal anonymous download request volume, with headroom for bursty legitimate use.
2. **Byte budget size and refill rate:** derive from normal anonymous egress (bytes per hour) and the file-size distribution of anonymous downloads. Also determine whether last month's egress was driven by request volume or by large files.
3. **Presigned URL expiry:** confirm the current configured value and how `hs_s3_proxy` treats expiry for long or resumed downloads, then pick a value on the order of seconds.
4. **Programmatic auth for ORCID-only accounts:** with OIDC enabled, Basic auth on download views is validated against Keycloak (`hs_core.authentication.BasicOIDCAuthentication`, a Keycloak password grant), so any user with a Keycloak password can authenticate scripts (e.g. `hsclient` username/password mode). CUAHSI SSO also offers ORCID login, brokered through Keycloak; an account created only via ORCID has no Keycloak password unless one was set, so Basic auth (and `hsclient`'s username/password mode, which is also what enables its S3 client) would fail for it. Such users can still use `hsclient` anonymously or via `hs_juptyerhub()` on CUAHSI JupyterHub (OAuth2 token from a browser login). Confirm whether ORCID-only accounts without a Keycloak password exist, and whether users can set one in the Keycloak account console; if so, link instructions from the `429` message and `llms.txt`.
5. **reCAPTCHA Enterprise cost during an attack:** each per-download CAPTCHA is one assessment. Confirm the pricing tier and free quota, and estimate assessment volume if many people download during an exhausted-budget period.
6. **Per-IP threshold and Cloud Armor tier:** derive the per-IP threshold from load balancer logs (accounting for shared campus/NAT IPs), and confirm the current Cloud Armor tier supports rate-limiting rules.
7. **Concurrent build cap for anonymous bags/zips:** a global cap on in-flight anonymous build tasks would protect Celery workers, but returns `429` at queue time. Check how `hsclient` handles `429` on bag/zip requests before adding one; the byte budget alone may be sufficient.
8. **Accuracy of the size estimate for zips/bags:** confirm `ResourceFile._size` is populated for all files (default is `-1`); fall back to a conservative estimate when it isn't.
9. **Characterize the last attack in the load balancer logs:** were the attacking IPs concentrated in a few ASNs or in cloud/VPN/proxy ranges, or spread across residential ISPs? Was there a dominant JA3/JA4 fingerprint or User-Agent? Concentrated → free ASN/fingerprint incident rules suffice; cloud/VPN/proxy → Cloud Armor Enterprise threat-intel lists (tagging) may be worth it; residential → rely on the app-level budgets.
