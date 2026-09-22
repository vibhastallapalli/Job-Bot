// Self-check for the content script's delivery state machine.
//   node extension/test_linkedin.js
// Runs linkedin.js in a VM with a stub chrome, a fake clock and just enough
// fake DOM for the readers. The selectors are not what is under test here,
// only that nothing is marked delivered before Flask says so.
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const assert = require("assert");

function harness({ cards = [], pane = null, stray = null, dom = null, enabled = true, href } = {}) {
  const timers = [];
  let seq = 0;
  const posts = [];
  let observerCb = null;
  let changeCb = null;
  let disconnected = false;
  let reads = 0;            // every DOM query the script makes, on or off
  let askedFor = null;      // the defaults it asked storage for
  // enabled: null models a storage the user has never touched — which is the
  // state after a browser restart, since the worker clears the flag then.
  const store = enabled === null ? {} : { enabled };

  const sandbox = {
    console,
    URL,
    location: { href, pathname: new URL(href).pathname },
    setTimeout: (fn, ms) => (timers.push({ id: ++seq, fn, ms }), seq),
    clearTimeout: (id) => {
      const i = timers.findIndex((t) => t.id === id);
      if (i >= 0) timers.splice(i, 1);
    },
    document: {
      body: {},
      // With a `dom` fixture every query runs against a real node tree; the
      // stub path below stays for the tests that only care about delivery,
      // and answers the card query only — a stub page has no anchors to walk.
      querySelectorAll: (sel) =>
        (reads++, dom ? dom.querySelectorAll(sel) : (sel.includes("occludable") ? cards : [])),
      // Only the pane lookup resolves to the pane. Anything else is a
      // document-wide query, which finds something only if `stray` says this
      // page has matching markup outside any recognised pane — the real
      // hazard, since #job-details is a page-level id that survives a renamed
      // pane wrapper.
      querySelector: (sel) => (reads++, dom
        ? dom.querySelector(sel)
        : (sel.includes("jobs-search__job-details") ? pane : (stray && stray.querySelector(sel)) || null)),
    },
    MutationObserver: class {
      constructor(cb) { observerCb = cb; }
      observe() {}
      disconnect() { disconnected = true; }
    },
    chrome: {
      runtime: {
        lastError: null,
        sendMessage: (msg, cb) => posts.push({ jobs: msg.jobs, cb }),
      },
      storage: {
        local: {
          get: (defaults, cb) => {
            if (defaults && "enabled" in defaults) askedFor = defaults;
            cb({ ...defaults, ...store });
          },
          set: (obj) => Object.assign(store, obj),
        },
        onChanged: { addListener: (cb) => { changeCb = cb; } },
      },
    },
  };

  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "linkedin.js"), "utf8"), sandbox);

  return {
    posts,
    store,
    get disconnected() { return disconnected; },
    tick(rounds = 1) {
      for (let i = 0; i < rounds; i++) timers.splice(0, timers.length).forEach((t) => t.fn());
      return this;
    },
    pendingDelays: () => timers.map((t) => t.ms),
    reads: () => reads,
    defaultsAsked: () => askedFor,
    // Flipping the popup switch: storage changes and the listener fires.
    setEnabled(v) {
      store.enabled = v;
      changeCb({ enabled: { newValue: v } });
      return this;
    },
    mutate() { observerCb([]); return this; },
    setPane(p) { pane = p; return this; },
    setDom(d) { dom = d; return this; },
    setCards(c) { cards = c; return this; },
    // A SPA route change: the URL moves, the document does not. Chrome injects
    // nothing here, which is exactly why the script has to already be running.
    softNavigate(to) {
      sandbox.location.href = to;
      sandbox.location.pathname = new URL(to).pathname;
      return this;
    },
  };
}

// Fake DOM. The readers only ever touch dataset, querySelector and innerText.
const el = (innerText, attrs = {}) => ({ innerText, getAttribute: (k) => attrs[k] ?? null, ...attrs });

const fakeCard = (id, { title, company, location, easyApply = false } = {}) => ({
  dataset: { occludableJobId: id },
  innerText: easyApply ? "Easy Apply" : "Posted 2 days ago",
  querySelector: (sel) => {
    if (sel.includes("__title") || sel.includes("container__link") || sel.includes("jobs/view"))
      return el(title, { "aria-label": title });
    if (sel.includes("subtitle") || sel.includes("primary-description") || sel.includes("company-name"))
      return el(company);
    if (sel.includes("caption") || sel.includes("metadata")) return el(location);
    return null;
  },
});

// `strip` is the whole metadata line as LinkedIn renders it, because that is
// what the extractor has to pick a location out of. Passing a pre-split
// location here would be the test flattering the code.
// `witness` says how (or whether) the top card identifies its own job:
//   "attr" — a [data-job-id] element, "href" — a /jobs/view/<id> link,
//   "none" — the top card exists but identifies nothing,
//   "missing" — no top card at all.
const fakePane = ({ jobId, witness = "attr", title, company, strip, description, applicants, applyUrl }) => {
  const topCard = {
    querySelector: (sel) => {
      if (sel.includes("data-job-id"))
        return witness === "attr" && jobId != null ? { getAttribute: () => String(jobId) } : null;
      if (sel.includes("/jobs/view/"))
        return witness === "href" && jobId != null
          ? { getAttribute: () => `/jobs/view/${jobId}/?refId=x` } : null;
      return null;
    },
  };
  return {
  querySelector: (sel) => {
    if (sel.startsWith("[class") && sel.includes("jobs-unified-top-card"))
      return witness === "missing" ? null : topCard;
    if (sel.startsWith("#job-details")) return el(description);
    if (sel.includes("description-content") || sel.includes("jobs-description")) return el(description);
    if (sel.includes("job-title") || sel.includes("t-24")) return el(title);
    if (sel.includes("company-name")) return el(company);
    if (sel.includes("primary-description") || sel.includes("__bullet")) {
      if (strip == null) return null;
      // A real querySelector("<container> span") returns the FIRST span, which
      // holds one segment — not the whole strip. Modelling that is what makes
      // the difference between the container selector and the span selector
      // visible to the test.
      return el(sel.trim().endsWith("span") ? strip.split(/[·\n]/)[0].trim() : strip);
    }
    if (sel.includes("apply-button") || sel.includes("jobs-s-apply")) {
      return applyUrl
        ? { innerText: "Apply", tagName: "A", href: applyUrl, querySelector: () => null }
        : { innerText: "Easy Apply", tagName: "BUTTON", querySelector: () => null };
    }
    if (sel.includes("tertiary-description") || sel.includes("tvm__text") || sel.includes("applicant-count"))
      return el(applicants);
    return null;
  },
  };
};

// ── A tiny DOM ──────────────────────────────────────────────────────────────
// The stubs above answer selectors by substring, which cannot model a walk up
// the tree — and the walk is the thing under test now. This is a real node
// tree with real parent links and real document order. Its selector engine
// covers only what linkedin.js uses: tag, #id, .class, [attr], [attr*='v'],
// compounds, comma lists and descendants. It is not a CSS engine.
const mk = (tag, attrs = {}, kids = []) => {
  const own = typeof kids === "string" ? kids : null;
  const children = own === null ? kids.filter(Boolean) : [];
  const node = {
    tagName: tag.toUpperCase(),
    children,
    parentElement: null,
    dataset: Object.fromEntries(
      Object.entries(attrs)
        .filter(([k, v]) => k.startsWith("data-") && v != null)
        .map(([k, v]) => [k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase()), String(v)])),
    getAttribute: (k) => (attrs[k] == null ? null : String(attrs[k])),
    get href() { return attrs.href; },
    get innerText() {
      return own !== null ? own : children.map((c) => c.innerText).filter(Boolean).join("\n");
    },
    querySelectorAll: (sel) => descendants(node).filter((d) => matches(d, sel)),
    querySelector: (sel) => node.querySelectorAll(sel)[0] || null,
  };
  for (const c of children) c.parentElement = node;
  return node;
};

const descendants = (n) => n.children.flatMap((c) => [c, ...descendants(c)]);

const compound = (n, sel) => {
  const tag = sel.match(/^[a-z][a-z0-9]*/i);
  if (tag && n.tagName !== tag[0].toUpperCase()) return false;
  const id = sel.match(/#([\w-]+)/);
  if (id && n.getAttribute("id") !== id[1]) return false;
  const classes = (n.getAttribute("class") || "").split(/\s+/);
  for (const [, c] of sel.matchAll(/\.([\w-]+)/g)) if (!classes.includes(c)) return false;
  for (const [, k, op, v] of sel.matchAll(/\[([\w-]+)(?:([*^$]?)=['"]?([^\]'"]+)['"]?)?\]/g)) {
    const have = n.getAttribute(k);
    if (have == null) return false;
    if (v !== undefined && (op === "*" ? !have.includes(v) : have !== v)) return false;
  }
  return true;
};

const matches = (n, sel) => sel.split(",").some((part) => {
  const chain = part.trim().split(/\s+/);
  if (!compound(n, chain.pop())) return false;
  while (chain.length) {
    const want = chain.pop();
    let p = n.parentElement;
    while (p && !compound(p, want)) p = p.parentElement;
    if (!p) return false;
    n = p;
  }
  return true;
});

// ── Fixtures ────────────────────────────────────────────────────────────────
// The LinkedIn that still names its classes. `witness` is how the top card
// identifies its job: "attr" a [data-job-id], "href" a /jobs/view/<id> link,
// "none" neither.
const legacyDom = ({ id, title, company, strip, description, applicants, witness = "attr" }) =>
  mk("div", { class: "scaffold-layout" }, [
    mk("div", { class: "jobs-search__job-details" }, [
      mk("div", { class: "jobs-unified-top-card" }, [
        mk("div", { "data-job-id": witness === "attr" ? id : null }, [
          mk("h1", { class: "job-details-jobs-unified-top-card__job-title" },
            witness === "href" ? [mk("a", { href: `/jobs/view/${id}/?refId=x` }, title)] : title),
        ]),
        mk("a", { class: "job-details-jobs-unified-top-card__company-name-link" }, company),
        mk("div", { class: "job-details-jobs-unified-top-card__primary-description-without-tagline" }, strip),
        mk("span", { class: "tvm__text" }, applicants),
        mk("button", { class: "jobs-apply-button" }, "Easy Apply"),
      ]),
      mk("article", { id: "job-details" }, [mk("p", {}, description)]),
    ]),
  ]);

// The LinkedIn on the screen today: every class is a build hash, no wrapper
// answers the old pane selectors, and #job-details is gone. The only stable
// signals left are the selected job's own /jobs/view/<id> link and the
// "About the job" heading — plus the sections that must NOT be scraped with
// it. `depth` is how far the title link sits below the pane's header block;
// nothing in the code may depend on its value.
const hashedDom = ({ id, title, company, description, depth = 6, list = [], titleAnchor = true }) => {
  const label = titleAnchor
    ? mk("a", { href: `/jobs/view/${id}/?eBP=CwEAAAA&refId=q` }, title)
    : mk("span", {}, title);
  let head = mk("h1", { class: "t9Kq" }, [label]);
  for (let i = 0; i < depth; i++) head = mk("div", { class: `w${i}Xz` }, [head]);
  const pane = mk("div", { class: "Bd4v" }, [
    mk("div", { class: "Jk2p" }, [head, mk("div", { class: "Lm8n" }, company)]),
    mk("div", { class: "Qr3s" }, [
      mk("h2", { class: "Tu5w" }, "About the job"),
      mk("div", { class: "Vx7y" }, description),
    ]),
    mk("section", { class: "Za1b" }, [
      mk("h2", { class: "Cd2e" }, "See how you compare to others who clicked apply"),
      mk("div", { class: "Fg3h" }, "You have 3 of 8 skills on the job description"),
    ]),
    mk("section", { class: "Ij4k" }, [
      mk("h2", { class: "Lm5n" }, "About the company"),
      mk("div", { class: "Op6q" }, `${company} · Semiconductors · 10,001+ employees`),
    ]),
  ]);
  return mk("div", { class: "Rs7t" }, [
    mk("ul", { class: "Uv8w" }, list.map((j) =>
      mk("li", { "data-occludable-job-id": j.id }, [
        mk("div", { class: "Xy9z" }, [
          mk("a", { href: `/jobs/view/${j.id}/?eBP=x`, "aria-label": j.title }, j.title),
        ]),
        mk("div", { class: "artdeco-entity-lockup__subtitle" }, j.company),
      ]))),
    mk("div", { class: "Ab0c" }, [mk("div", { class: "De1f" }, [pane])]),
  ]);
};

const SEARCH = "https://www.linkedin.com/jobs/search/?currentJobId=111";
const LIST = "https://www.linkedin.com/jobs/search/";
const urlOf = (id) => `https://www.linkedin.com/jobs/view/${id}/`;

const AMD = { title: "Mech Co-op", company: "AMD", location: "Markham, ON" };
const DETAIL = {
  jobId: "111",
  title: "Mech Co-op",
  company: "AMD",
  strip: "Markham, ON · 2 weeks ago · 31 applicants",
  description: "Design cooling systems.",
  applicants: "31 applicants",
  applyUrl: "https://careers.amd.com/x",
};

// 1. failed POST -> retry -> successful POST
function testRetryAfterFailure() {
  const h = harness({
    cards: [fakeCard("111", AMD), fakeCard("222", { title: "Design Intern", company: "Tesla", location: "Toronto, ON" })],
    href: LIST,
  });
  h.tick();
  assert.strictEqual(h.posts.length, 1);
  assert.strictEqual(h.posts[0].jobs.length, 2);

  h.posts[0].cb({ ok: false, error: "Failed to fetch" });    // Flask is down
  assert.strictEqual(h.store.queued, 2, "a failed batch goes back to the outbox");
  assert.deepStrictEqual(h.pendingDelays(), [5000], "a retry timer is armed");

  h.mutate().tick();
  assert.strictEqual(h.posts.length, 2, "the outbox retries, it does not re-extract");
  // Spread first: arrays built inside the VM have the VM's Array prototype.
  assert.deepStrictEqual([...h.posts[1].jobs].map((j) => j.url), [urlOf("111"), urlOf("222")],
    "the same two jobs come back");
  assert.strictEqual(h.posts[1].jobs[0].company, "AMD", "the payload survived the round trip");

  h.posts[1].cb({ ok: false });
  assert.deepStrictEqual(h.pendingDelays(), [10000], "backoff doubles");
  h.tick();
  h.posts[2].cb({ ok: true, saved: 2 });                     // Flask is back

  assert.strictEqual(h.store.queued, 0, "the outbox drains on success");
  assert.deepStrictEqual(h.pendingDelays(), [], "the retry timer stops once the queue is empty");
  h.mutate().tick(2);
  assert.strictEqual(h.posts.length, 3, "delivered jobs are never sent again");
  console.log("  ok  failed POST -> retry -> successful POST");
}

// 2. a description that loads while the card POST is in flight
function testDetailDuringInflight() {
  const h = harness({ cards: [fakeCard("111", AMD)], href: SEARCH });
  h.tick();
  const cardPost = h.posts[0];
  assert.strictEqual(cardPost.jobs[0].description, undefined, "the card payload carries no description");

  h.setPane(fakePane(DETAIL)).mutate().tick();               // you click the job
  assert.strictEqual(h.posts.length, 1, "one request in flight at a time");

  cardPost.cb({ ok: true, saved: 1 });
  assert.strictEqual(h.posts.length, 2, "the detail captured mid-flight goes out next");
  const detail = h.posts[1].jobs[0];
  assert.strictEqual(detail.url, urlOf("111"));
  assert.strictEqual(detail.description, "Design cooling systems.");
  assert.strictEqual(detail.apply_url, "https://careers.amd.com/x");
  assert.strictEqual(detail.applicant_count, 31);

  h.posts[1].cb({ ok: true, saved: 1 });
  assert.strictEqual(h.store.queued, 0);
  h.mutate().tick(2);
  assert.strictEqual(h.posts.length, 2, "nothing is re-extracted once both passes are stored");
  console.log("  ok  detail captured during an in-flight card POST is not lost");
}

// 3. same race, but the card POST fails and the two payloads must merge
function testDetailMergesIntoFailedCard() {
  const h = harness({ cards: [fakeCard("111", { ...AMD, easyApply: true })], href: SEARCH });
  h.tick();
  const cardPost = h.posts[0];
  assert.strictEqual(cardPost.jobs[0].easy_apply, true, "the card saw an Easy Apply badge");

  h.setPane(fakePane(DETAIL)).mutate().tick();
  cardPost.cb({ ok: false });

  h.tick();
  const merged = h.posts[1].jobs;
  assert.strictEqual(merged.length, 1, "card and detail for one job merge into one payload");
  assert.strictEqual(merged[0].company, "AMD", "card fields survived");
  assert.strictEqual(merged[0].description, "Design cooling systems.", "detail fields survived");
  assert.strictEqual(merged[0].easy_apply, false, "the detail's answer wins over the card's guess");
  console.log("  ok  a failed card POST merges with the detail captured meanwhile");
}

// 4. batches are chunked to the server's limit
function testChunking() {
  const cards = Array.from({ length: 250 }, (_, i) =>
    fakeCard(String(1000 + i), { title: "Job " + i, company: "Co", location: "Toronto, ON" }));
  const h = harness({ cards, href: LIST });
  h.tick();
  assert.strictEqual(h.posts[0].jobs.length, 200, "the first batch is capped at the server's limit");

  h.posts[0].cb({ ok: true, saved: 200 });
  assert.strictEqual(h.posts.length, 2, "the remainder follows immediately");
  assert.strictEqual(h.posts[1].jobs.length, 50);
  h.posts[1].cb({ ok: true, saved: 50 });
  assert.strictEqual(h.store.queued, 0);

  const urls = new Set([...h.posts[0].jobs, ...h.posts[1].jobs].map((j) => j.url));
  assert.strictEqual(urls.size, 250, "every card was sent exactly once");
  console.log("  ok  250 cards chunk into 200 + 50");
}

// 5. a dead service worker is a failure, not a success
function testWorkerDeath() {
  const h = harness({ cards: [fakeCard("111", AMD)], href: LIST });
  h.tick();
  h.posts[0].cb(undefined);                                  // port closed, no response
  assert.strictEqual(h.store.queued, 1, "an unanswered message does not count as delivered");
  h.tick();
  assert.strictEqual(h.posts.length, 2, "and it is retried");
  console.log("  ok  an unanswered sendMessage is retried");
}

// 6. the location is chosen by content, whatever order LinkedIn renders it in
function testLocationVariants() {
  const cases = [
    // strip as rendered                                               company                  expected
    ["Markham, ON · 2 weeks ago · 31 applicants",                      "AMD",                  "Markham, ON"],
    ["AMD · Markham, ON · 3 days ago",                                 "AMD",                  "Markham, ON"],
    ["AMD · Markham, ON · Reposted 3 days ago · Over 100 applicants",  "AMD",                  "Markham, ON"],
    ["Toronto, Ontario, Canada · 1 week ago · Over 200 applicants",    "AMD",                  "Toronto, Ontario, Canada"],
    ["Remote · 2 days ago",                                            "Shopify",              "Remote"],
    ["United States · Just now · Be among the first 25 applicants",    "Stripe",               "United States"],
    ["Richmond Hill, ON (Hybrid) · 4 days ago",                        "AMD",                  "Richmond Hill, ON (Hybrid)"],
    // "Chicago" contains "ago" — the date filter must respect word boundaries
    ["Chicago, IL · 2 weeks ago",                                      "Boeing",               "Chicago, IL"],
    // a company with a comma in it, which is why "looks like a city" is not the test
    ["Bausch, Lomb · Markham, ON · 3 days ago",                        "Bausch, Lomb",         "Markham, ON"],
    // the strip carries no location at all
    ["AMD · 2 weeks ago",                                              "AMD",                  null],
    // company text itself is dirty, so the comparison has to normalise it
    ["AMD",                                                            "AMD · 10,001+ employees", null],
    // newline-separated variant
    ["Markham, ON\n2 weeks ago\n31 applicants",                        "AMD",                  "Markham, ON"],
    // non-breaking space padding around the separators
    ["Markham, ON  ·  2 weeks ago",                          "AMD",                  "Markham, ON"],
  ];

  for (const [strip, company, expected] of cases) {
    const h = harness({
      pane: fakePane({ jobId: "111", title: "Mech Co-op", company, strip, description: "Design cooling systems." }),
      href: SEARCH,
    });
    h.tick();
    const job = h.posts[0].jobs[0];
    // merge() drops null fields, so "no location" reaches the wire as an absent
    // key rather than an explicit null. Both mean the same to the server.
    assert.strictEqual(job.location ?? null, expected,
      `strip ${JSON.stringify(strip)} with company ${JSON.stringify(company)} ` +
      `gave ${JSON.stringify(job.location)}, expected ${JSON.stringify(expected)}`);
    assert.strictEqual(job.description, "Design cooling systems.", "the rest of the payload still ships");
  }
  console.log(`  ok  location picked by content across ${cases.length} strip variants`);
}

// 7. a renamed class costs the field, it does not corrupt it
function testRenamedLocationClass() {
  const h = harness({
    pane: fakePane({ jobId: "111", title: "Mech Co-op", company: "AMD", strip: null,
                     description: "Design cooling systems.", applyUrl: "https://careers.amd.com/x" }),
    href: SEARCH,
  });
  h.tick();
  const job = h.posts[0].jobs[0];
  assert.strictEqual(job.location ?? null, null, "no location selector matched, so none is claimed");
  assert.strictEqual(job.company, "AMD", "everything else is still captured");
  assert.strictEqual(job.apply_url, "https://careers.amd.com/x");
  console.log("  ok  a location selector that matches nothing yields null, not a wrong value");
}

// 8. no detail pane means no detail payload, not a document-wide guess
function testMissingPane() {
  // The pane wrapper has been renamed, but the markup is still on the page —
  // reading the document would happily scrape it, from whatever matched first.
  const h = harness({
    cards: [fakeCard("111", AMD)],
    pane: null,
    stray: fakePane({ jobId: "111", title: "Mech Co-op", company: "AMD", strip: "AMD · Markham, ON · 3 days ago",
                      description: "Design cooling systems." }),
    href: SEARCH,
  });
  h.tick();
  assert.strictEqual(h.posts[0].jobs.length, 1, "only the card is sent");
  assert.strictEqual(h.posts[0].jobs[0].description, undefined,
    "nothing was scraped out of the wider document");
  console.log("  ok  a missing detail pane yields no detail payload");
}

// 9. the script loads on all of linkedin.com, so it has to gate itself
function testDirectLoadOnJobs() {
  const h = harness({ cards: [fakeCard("111", AMD)], href: LIST });
  h.tick();
  assert.strictEqual(h.posts.length, 1, "a document that opened on /jobs/ captures immediately");
  assert.strictEqual(h.posts[0].jobs[0].url, urlOf("111"));
  console.log("  ok  direct load on /jobs/* captures");
}

function testSoftNavigationIntoJobs() {
  // The tab opened on /feed, so Chrome injected the script there — and never
  // gets another chance, because a pushState into /jobs creates no document.
  const h = harness({ cards: [fakeCard("111", AMD)], href: "https://www.linkedin.com/feed/" });
  h.tick(2);
  assert.strictEqual(h.posts.length, 0, "nothing is read or sent while off Jobs");

  h.softNavigate(LIST).mutate().tick();
  assert.strictEqual(h.posts.length, 1, "capture starts on entering Jobs, with no refresh");
  assert.strictEqual(h.posts[0].jobs[0].company, "AMD");
  console.log("  ok  /feed -> soft navigation into /jobs/* starts capture without a refresh");
}

function testNoExtractionOffJobs() {
  // Gating only the POST would still read other LinkedIn pages into memory.
  // This pins the stronger property: off Jobs, nothing is even looked at.
  const h = harness({ cards: [], href: "https://www.linkedin.com/feed/" });
  h.setCards([fakeCard("444", { title: "STALE", company: "Feed Co", location: "Nowhere" })])
   .mutate().tick(2);
  assert.strictEqual(h.posts.length, 0, "nothing sent from /feed");

  // Paths that merely contain "jobs" are not the Jobs section: a company page
  // like /company/jobsohio, or anyone whose profile slug ends in -jobs.
  for (const other of ["https://www.linkedin.com/in/steve-jobs/",
                       "https://www.linkedin.com/company/jobsohio/about/"]) {
    h.softNavigate(other).mutate().tick(2);
    assert.strictEqual(h.posts.length, 0, `captured on ${other}`);
  }

  // Same job id, now on Jobs, with the content that should actually be stored.
  h.setCards([fakeCard("444", { title: "Real Title", company: "AMD", location: "Markham, ON" })])
   .softNavigate(LIST).mutate().tick();
  assert.strictEqual(h.posts.length, 1);
  assert.strictEqual(h.posts[0].jobs[0].title, "Real Title",
    "a page outside Jobs was read and cached");
  console.log("  ok  no extraction at all while off /jobs/*");
}

// The Jobs home can appear as a bare /jobs with no trailing slash.
function testBareJobsPath() {
  const h = harness({ cards: [fakeCard("111", AMD)], href: "https://www.linkedin.com/feed/" });
  h.tick(2);
  assert.strictEqual(h.posts.length, 0);
  h.softNavigate("https://www.linkedin.com/jobs").mutate().tick();
  assert.strictEqual(h.posts.length, 1, "/jobs without a trailing slash is still Jobs");
  console.log("  ok  bare /jobs counts as Jobs");
}

function testLeavingJobsStops() {
  const h = harness({ cards: [fakeCard("111", AMD)], href: LIST });
  h.tick();
  h.posts[0].cb({ ok: true, saved: 1 });

  h.softNavigate("https://www.linkedin.com/feed/")
   .setCards([fakeCard("222", { title: "Design Intern", company: "Tesla", location: "Toronto, ON" })])
   .setPane(fakePane({ title: "x", company: "y", strip: "Toronto, ON · 1 day ago", description: "desc" }))
   .mutate().tick(3);
  assert.strictEqual(h.posts.length, 1, "no extraction and no POST once the tab leaves Jobs");

  // A backlog is held, not dropped, and goes out when the tab returns.
  h.softNavigate(LIST).mutate().tick();
  assert.strictEqual(h.posts.length, 2, "capture resumes on return");
  assert.strictEqual(h.posts[1].jobs[0].url, urlOf("222"));
  console.log("  ok  leaving /jobs/* stops extraction and sending, returning resumes it");
}

function testUndeliveredBacklogSurvivesLeavingJobs() {
  const h = harness({ cards: [fakeCard("111", AMD)], href: LIST });
  h.tick();
  h.posts[0].cb({ ok: false });                       // Flask down
  assert.strictEqual(h.store.queued, 1);

  h.softNavigate("https://www.linkedin.com/feed/").tick(3);
  assert.strictEqual(h.posts.length, 1, "the retry does not fire off Jobs");
  assert.strictEqual(h.store.queued, 1, "but the batch is still held");

  h.softNavigate(LIST).mutate().tick();
  assert.strictEqual(h.posts.length, 2, "and goes out on return");
  h.posts[1].cb({ ok: true, saved: 1 });
  assert.strictEqual(h.store.queued, 0);
  console.log("  ok  an undelivered batch waits out a trip off Jobs");
}

function testNavigationWithinJobs() {
  const h = harness({ cards: [fakeCard("111", AMD)], href: LIST });
  h.tick();
  h.posts[0].cb({ ok: true, saved: 1 });              // the card lands

  // Clicking a card: pushState to ?currentJobId=111 and the detail pane opens.
  h.softNavigate(SEARCH).setPane(fakePane(DETAIL)).mutate().tick();
  assert.strictEqual(h.posts.length, 2, "the detail pass runs after an in-Jobs route change");
  assert.strictEqual(h.posts[1].jobs[0].description, "Design cooling systems.");
  assert.strictEqual(h.posts[1].jobs[0].location, "Markham, ON");
  h.posts[1].cb({ ok: true, saved: 1 });

  // A different search, new results, same document.
  h.softNavigate("https://www.linkedin.com/jobs/search/?keywords=design")
   .setPane(null)
   .setCards([fakeCard("333", { title: "CAD Intern", company: "Magna", location: "Aurora, ON" })])
   .mutate().tick();
  assert.strictEqual(h.posts.length, 3, "a new search in the same document keeps capturing");
  assert.strictEqual(h.posts[2].jobs[0].url, urlOf("333"));
  console.log("  ok  route changes within /jobs/* keep capturing");
}

function testRefreshOnJobs() {
  // A refresh is a new document, so a fresh harness is the faithful model:
  // in-memory dedupe starts empty and the same jobs are re-sent. That is safe
  // only because the server upserts — the property test_ingest.py pins.
  const cards = [fakeCard("111", AMD)];
  const first = harness({ cards, href: LIST });
  first.tick();
  first.posts[0].cb({ ok: true, saved: 1 });

  const second = harness({ cards, href: LIST });
  second.tick();
  assert.strictEqual(second.posts.length, 1, "a refreshed page captures again");
  assert.strictEqual(second.posts[0].jobs[0].url, urlOf("111"));
  console.log("  ok  refresh on /jobs/* still captures");
}

// ── Job identity during pane transitions (#7, #9) ───────────────────────────
const at = (id) => `https://www.linkedin.com/jobs/search/?currentJobId=${id}`;
const paneFor = (id, { witness = "attr", title, company } = {}) =>
  fakePane({
    jobId: id, witness,
    title: title ?? `Job ${id}`,
    company: company ?? `Co ${id}`,
    strip: "Markham, ON · 2 days ago",
    description: `Description of ${id}`,
  });

function testStalePaneNeverAttributed() {
  const h = harness({ pane: paneFor("111"), href: at("111") });
  h.tick();
  // A pane that can vouch for itself is captured on the first settled scan —
  // the identity check must not cost an extra round trip.
  assert.strictEqual(h.posts.length, 1, "a confirmed pane is captured immediately");
  h.posts[0].cb({ ok: true, saved: 1 });

  // You click B. The URL moves at once; the pane keeps showing ALL of A while
  // B is fetched — and keeps showing it across many scans, not just one.
  h.softNavigate(at("222"));
  for (let i = 0; i < 6; i++) h.mutate().tick();
  assert.strictEqual(h.posts.length, 1, "A's details were queued under B's id");

  // B finally paints.
  h.setPane(paneFor("222")).mutate().tick();
  assert.strictEqual(h.posts.length, 2);
  assert.strictEqual(h.posts[1].jobs[0].url, urlOf("222"));
  assert.strictEqual(h.posts[1].jobs[0].description, "Description of 222");
  console.log("  ok  a stale pane is never attributed, however long it lingers");
}

function testRapidJobClicks() {
  const h = harness({ pane: paneFor("111"), href: at("111") });
  h.tick();
  h.posts[0].cb({ ok: true, saved: 1 });

  h.softNavigate(at("222")).mutate().tick();                          // url B, pane still A
  h.softNavigate(at("333")).setPane(paneFor("222")).mutate().tick();  // url C, pane now B
  h.setPane(paneFor("333")).mutate().tick();                          // pane catches up to C

  const sent = [];
  for (const p of h.posts) for (const j of p.jobs) sent.push(j);
  for (const j of sent) {
    const id = j.url.match(/(\d+)/)[1];
    assert.strictEqual(j.description, `Description of ${id}`,
      `job ${id} was given another job's description`);
  }
  assert.deepStrictEqual(sent.map((j) => j.url).sort(), [urlOf("111"), urlOf("333")].sort(),
    "B is skipped — you moved on before its pane ever settled");
  console.log("  ok  rapid A -> B -> C never crosses descriptions between jobs");
}

function testHrefWitness() {
  const h = harness({ pane: paneFor("111", { witness: "href" }), href: at("111") });
  h.tick();
  assert.strictEqual(h.posts.length, 1, "a /jobs/view/ link in the top card is a valid witness");
  assert.strictEqual(h.posts[0].jobs[0].url, urlOf("111"));

  const stale = harness({ pane: paneFor("111", { witness: "href" }), href: at("222") });
  stale.tick(2);
  assert.strictEqual(stale.posts.length, 0, "and it still catches a mismatch");
  console.log("  ok  an href in the top card works as a witness");
}

function testCardDataConfirmsWhenNoWitness() {
  const h = harness({
    cards: [fakeCard("111", AMD)],
    pane: fakePane({ witness: "none", title: "Mech Co-op", company: "AMD",
                     strip: "Markham, ON · 2 days ago", description: "Design cooling systems." }),
    href: SEARCH,
  });
  h.tick();
  const job = h.posts[0].jobs[0];
  assert.strictEqual(job.url, urlOf("111"));
  assert.strictEqual(job.description, "Design cooling systems.",
    "title+company matched the known card, so the pane should be trusted");
  console.log("  ok  card title+company confirms a pane with no id of its own");
}

function testCardDataRejectsWhenNoWitness() {
  // The card we know about is Tesla's; the pane is showing AMD's job.
  const h = harness({
    cards: [fakeCard("222", { title: "Design Intern", company: "Tesla", location: "Toronto, ON" })],
    pane: fakePane({ witness: "none", title: "Mech Co-op", company: "AMD",
                     strip: "Markham, ON · 2 days ago", description: "AMD's description." }),
    href: at("222"),
  });
  h.tick();
  assert.strictEqual(h.posts[0].jobs.length, 1, "only the card went out");
  assert.strictEqual(h.posts[0].jobs[0].description, undefined,
    "another job's description was attached");

  // The harder case: one company posting two similar jobs. Company alone
  // agrees, so only comparing the title as well catches this.
  const same = harness({
    cards: [fakeCard("222", { title: "Mechanical Engineer II", company: "AMD", location: "Markham, ON" })],
    pane: fakePane({ witness: "none", title: "Mechanical Engineer", company: "AMD",
                     strip: "Markham, ON · 2 days ago", description: "The other AMD job." }),
    href: at("222"),
  });
  same.tick();
  assert.strictEqual(same.posts[0].jobs[0].description, undefined,
    "a sibling job at the same company was accepted as this one");

  // And the mirror: the same common job title at a different company.
  const title = harness({
    cards: [fakeCard("222", { title: "Mechanical Engineer", company: "Tesla", location: "Toronto, ON" })],
    pane: fakePane({ witness: "none", title: "Mechanical Engineer", company: "AMD",
                     strip: "Markham, ON · 2 days ago", description: "AMD's version of the role." }),
    href: at("222"),
  });
  title.tick();
  assert.strictEqual(title.posts[0].jobs[0].description, undefined,
    "the same title at a different company was accepted");
  console.log("  ok  mismatched title+company blocks the detail payload");
}

function testNoIdentityNoQueue() {
  const h = harness({
    pane: fakePane({ witness: "none", title: "Mech Co-op", company: "AMD",
                     strip: "Markham, ON · 2 days ago", description: "Design cooling systems." }),
    href: SEARCH,
  });
  h.tick(3);
  assert.strictEqual(h.posts.length, 0,
    "no pane id and no known card means no detail payload at all");
  console.log("  ok  a pane that cannot prove its identity is not captured");
}

function testPathBeatsCurrentJobId() {
  const h = harness({
    pane: paneFor("111"),
    href: "https://www.linkedin.com/jobs/view/111/?currentJobId=222",
  });
  h.tick();
  assert.strictEqual(h.posts.length, 1);
  assert.strictEqual(h.posts[0].jobs[0].url, urlOf("111"),
    "a leftover currentJobId won over the path");
  console.log("  ok  /jobs/view/<id> outranks a leftover currentJobId");
}

// ── Live DOM discovery (class hashing) ──────────────────────────────────────
const INSIGHTS = "See how you compare";
const DESC = "Design cooling systems for datacentre GPUs.\nRequirements: SolidWorks, 3rd year standing.";

// The named-class LinkedIn, driven through a real node tree rather than the
// substring stubs — the legacy path has to keep working unchanged.
function testLegacyDomFixture() {
  for (const witness of ["attr", "href"]) {
    const h = harness({
      dom: legacyDom({ id: "111", title: "Mech Co-op", company: "AMD",
                       strip: "Markham, ON · 2 weeks ago · 31 applicants",
                       description: DESC, applicants: "31 applicants", witness }),
      href: at("111"),
    });
    h.tick();
    const job = h.posts[0].jobs[0];
    assert.strictEqual(job.url, urlOf("111"), `witness ${witness}`);
    assert.strictEqual(job.title, "Mech Co-op");
    assert.strictEqual(job.company, "AMD");
    assert.strictEqual(job.location, "Markham, ON");
    assert.strictEqual(job.description, DESC, "#job-details is still where the description lives");
    assert.strictEqual(job.applicant_count, 31);
    assert.strictEqual(job.easy_apply, true);
  }

  // And the stale-pane rule holds in the real tree too: the top card still
  // says 111 while the URL has already moved to 222.
  const stale = harness({
    dom: legacyDom({ id: "111", title: "Mech Co-op", company: "AMD",
                     strip: "Markham, ON · 2 weeks ago", description: DESC }),
    href: at("222"),
  });
  stale.tick(2);
  assert.strictEqual(stale.posts.length, 0, "a legacy pane showing another job was captured");
  console.log("  ok  legacy class-based DOM still captures, and still rejects a stale pane");
}

// The DOM on the screen today: no pane wrapper, no #job-details, every class
// a build hash. Only the selected job's own link and the heading are left.
function testHashedDomDetail() {
  // The depth between the title link and the pane is not a constant anywhere
  // in the code, so both a shallow and a deep tree must work.
  for (const depth of [1, 9]) {
    const h = harness({
      dom: hashedDom({ id: "111", title: "Mech Co-op", company: "AMD", description: DESC, depth }),
      href: at("111"),
    });
    h.tick();
    assert.strictEqual(h.posts.length, 1, `depth ${depth}: nothing captured`);
    const job = h.posts[0].jobs[0];
    assert.strictEqual(job.url, urlOf("111"));
    assert.strictEqual(job.description, DESC,
      `depth ${depth}: description was ${JSON.stringify(job.description)}`);
    assert.ok(!job.description.includes(INSIGHTS), "the candidate-insights section was scraped in");
    assert.ok(!job.description.includes("Semiconductors"), "the company section was scraped in");
    assert.ok(!job.description.includes("About the job"), "the heading itself was kept");
  }

  // Bounded, not unbounded: a tree deeper than the walk allows yields nothing
  // rather than climbing until it finds any heading anywhere on the page.
  const far = harness({
    dom: hashedDom({ id: "111", title: "Mech Co-op", company: "AMD", description: DESC, depth: 14 }),
    href: at("111"),
  });
  far.tick(2);
  assert.strictEqual(far.posts.length, 0, "the upward walk is not bounded");
  console.log("  ok  hashed DOM: the title link finds the root, only the About-the-job section is taken");
}

// The hazard the bound exists for: the results list links to the job too, and
// a long enough walk out of a card reaches the layout that holds both list and
// pane — which is the previous job's description under the new job's id.
function testHashedStaleRootNeverAttributed() {
  const jobs = [
    { id: "111", title: "Mech Co-op", company: "AMD" },
    { id: "222", title: "Design Intern", company: "Tesla" },
    { id: "333", title: "CAD Intern", company: "Magna" },
  ];
  const showing = (id) => {
    const j = jobs.find((x) => x.id === id);
    return hashedDom({ id, title: j.title, company: j.company, description: `Description of ${id}`, list: jobs });
  };

  const h = harness({ dom: showing("111"), href: at("111") });
  h.tick();
  h.posts[0].cb({ ok: true, saved: h.posts[0].jobs.length });

  // Click B: the URL moves at once, the pane keeps painting A for a while.
  h.softNavigate(at("222"));
  for (let i = 0; i < 6; i++) h.mutate().tick();

  // Click C before B ever settled, then let the pane land on C.
  h.softNavigate(at("333"));
  h.mutate().tick();
  h.setDom(showing("333")).mutate().tick();

  const sent = [];
  for (const post of h.posts) for (const j of post.jobs) if (j.description) sent.push(j);
  for (const j of sent) {
    const id = j.url.match(/(\d+)/)[1];
    assert.strictEqual(j.description, `Description of ${id}`,
      `job ${id} was given another job's description`);
  }
  assert.deepStrictEqual(sent.map((j) => j.url).sort(), [urlOf("111"), urlOf("333")].sort(),
    "B is skipped — you moved on before its pane ever settled");
  console.log("  ok  hashed DOM: a stale pane is never attributed, however long it lingers");
}

// A list card for the job is not a pane. Its anchor matches the id, so the
// only thing separating it from a false capture is the walk giving up once it
// leaves the pane.
function testHashedListCardIsNotAPane() {
  const jobs = [{ id: "222", title: "Design Intern", company: "Tesla" }];
  const h = harness({
    dom: hashedDom({ id: "111", title: "Mech Co-op", company: "AMD",
                     description: "AMD's description.", list: jobs }),
    href: at("222"),
  });
  h.tick(2);
  const card = h.posts[0].jobs.find((j) => j.url === urlOf("222"));
  assert.ok(card, "the card itself should still be captured");
  assert.strictEqual(card.description, undefined,
    "a list-card anchor was walked up into the pane of a different job");
  console.log("  ok  hashed DOM: a results-list anchor alone never yields a description");
}

// No anchor for the candidate id and no legacy wrapper to run the card
// title+company fallback against: fail closed.
function testHashedNoWitnessFailsClosed() {
  const h = harness({
    cards: [],
    dom: hashedDom({ id: "111", title: "Mech Co-op", company: "AMD",
                     description: DESC, titleAnchor: false }),
    href: at("111"),
  });
  h.tick(3);
  assert.strictEqual(h.posts.length, 0,
    "a pane that cannot prove its identity was captured anyway");
  console.log("  ok  hashed DOM with no job link: no witness, no capture");
}

// 1112223 contains 111. Matching on the substring alone would hand one job's
// description to another.
function testHashedIdPrefixNotAccepted() {
  const h = harness({
    dom: hashedDom({ id: "1112223", title: "Other Job", company: "AMD", description: DESC }),
    href: at("111"),
  });
  h.tick(2);
  assert.strictEqual(h.posts.length, 0, "an id that merely starts with the candidate was accepted");
  console.log("  ok  hashed DOM: /jobs/view/1112223 is not /jobs/view/111");
}

// ── The capture switch ──────────────────────────────────────────────────────
// Capture is a thing you turn on for a session, not a thing that runs because
// the extension is installed. These pin both halves: off by default, and off
// meaning off immediately rather than at the next batch.
function testCaptureDefaultsOff() {
  const h = harness({ cards: [fakeCard("111", AMD)], enabled: null, href: LIST });
  h.tick(3);
  assert.strictEqual(h.defaultsAsked().enabled, false,
    "the content script asks storage for a default of enabled:true");
  assert.strictEqual(h.reads(), 0, "the DOM was read before capture was ever enabled");
  assert.strictEqual(h.posts.length, 0, "jobs were captured before capture was enabled");

  // The user opens the popup and ticks the box.
  h.setEnabled(true).mutate().tick();
  assert.strictEqual(h.posts.length, 1, "capture did not start when enabled");
  assert.strictEqual(h.posts[0].jobs[0].url, urlOf("111"));
  console.log("  ok  capture is off until explicitly enabled, then starts");
}

function testDisablingStopsReadingAndSending() {
  const h = harness({ cards: [fakeCard("111", AMD)], href: LIST });
  h.tick();
  assert.strictEqual(h.posts.length, 1);
  h.posts[0].cb({ ok: false });                    // JobBot is down, so a retry is armed
  assert.deepStrictEqual(h.pendingDelays(), [5000], "a retry timer is armed");

  h.setEnabled(false);
  assert.deepStrictEqual(h.pendingDelays(), [], "switching off left a delivery timer armed");

  const readsWhenOff = h.reads();
  h.setCards([fakeCard("222", { title: "Design Intern", company: "Tesla", location: "Toronto, ON" })])
   .setPane(fakePane(DETAIL))
   .mutate().tick(3);
  assert.strictEqual(h.reads(), readsWhenOff, "the DOM was still being read with capture off");
  assert.strictEqual(h.posts.length, 1, "a POST went out with capture off");

  // The backlog is held, not discarded, and goes out when you switch back on.
  assert.strictEqual(h.store.queued, 1, "the undelivered batch was dropped on switch-off");
  h.setEnabled(true).mutate().tick();
  assert.strictEqual(h.posts.length, 2, "capture did not resume when switched back on");
  console.log("  ok  switching capture off stops DOM reads and deliveries at once");
}

// The queue ceiling silently ate jobs before; the popup has to be able to say
// so, because "43 waiting" and "43 waiting, 200 lost" need different answers.
function testDroppedRecordsAreCounted() {
  const cards = Array.from({ length: 700 }, (_, i) =>
    fakeCard(String(2000 + i), { title: "Job " + i, company: "Co", location: "Toronto, ON" }));
  const h = harness({ cards, href: LIST });
  h.tick();                                        // 200 in flight, the rest queued
  h.posts[0].cb({ ok: false });                    // JobBot is down: all of it is backlog

  assert.strictEqual(h.store.queued, 500, "the outbox is held at its ceiling");
  assert.strictEqual(h.store.dropped, 200, "jobs were evicted at the ceiling uncounted");
  assert.strictEqual(h.store.queued + h.store.dropped, 700,
    "every card is either waiting or counted as dropped");
  console.log(`  ok  ${h.store.dropped} jobs dropped at the queue ceiling are reported, not lost silently`);
}

// ── Credentials and network reach ───────────────────────────────────────────
// Static, because the point is that the capability is absent from the source,
// not that one code path happens not to reach it.
const SRC = (f) => fs.readFileSync(path.join(__dirname, f), "utf8");
const EXT_JS = ["linkedin.js", "background.js", "popup.js"];

function testNoCredentialAccessAnywhere() {
  // Reading any of these would put a LinkedIn session credential inside the
  // extension, which is the one thing passive capture must never do.
  const banned = [
    /document\s*\.\s*cookie/, /chrome\s*\.\s*cookies/, /\blocalStorage\b/,
    /\bsessionStorage\b/, /\bindexedDB\b/, /navigator\s*\.\s*credentials/,
    /\bcaches\b/, /getAuthToken/,
  ];
  for (const file of EXT_JS) {
    const src = SRC(file);
    for (const re of banned)
      assert.ok(!re.test(src), `${file} touches ${re} — credentials must never be read`);
  }
  console.log("  ok  no cookie, storage-credential or auth-token access in any extension script");
}

function testContentScriptMakesNoRequests() {
  // The content script runs inside linkedin.com, so a request from here is a
  // request *as you*, authenticated with your session. It has none: everything
  // it ships goes through the worker, which can only reach loopback.
  const src = SRC("linkedin.js");
  for (const re of [/\bfetch\s*\(/, /XMLHttpRequest/, /sendBeacon/, /\bWebSocket\b/,
                    /EventSource/, /\bimport\s*\(/, /new\s+Image\b/])
    assert.ok(!re.test(src), `linkedin.js can issue network requests via ${re}`);
  console.log("  ok  the content script issues no requests of any kind");
}

function testNoLinkedInInteraction() {
  // Passive means passive: no clicking, no scrolling, no navigation. This is
  // an account-safety property as much as a security one — automated
  // interaction is what gets an account flagged.
  const src = SRC("linkedin.js");
  for (const re of [/\.click\s*\(/, /scrollIntoView/, /\bwindow\s*\.\s*scroll/,
                    /dispatchEvent/, /location\s*\.\s*(assign|replace|href\s*=)/,
                    /history\s*\.\s*(push|replace)State/, /\.submit\s*\(/])
    assert.ok(!re.test(src), `linkedin.js interacts with LinkedIn via ${re}`);
  console.log("  ok  the content script never clicks, scrolls, navigates or submits");
}

testRetryAfterFailure();
testDetailDuringInflight();
testDetailMergesIntoFailedCard();
testChunking();
testWorkerDeath();
testLocationVariants();
testRenamedLocationClass();
testMissingPane();
testDirectLoadOnJobs();
testSoftNavigationIntoJobs();
testNoExtractionOffJobs();
testBareJobsPath();
testLeavingJobsStops();
testUndeliveredBacklogSurvivesLeavingJobs();
testNavigationWithinJobs();
testRefreshOnJobs();
testStalePaneNeverAttributed();
testRapidJobClicks();
testHrefWitness();
testCardDataConfirmsWhenNoWitness();
testCardDataRejectsWhenNoWitness();
testNoIdentityNoQueue();
testPathBeatsCurrentJobId();
testLegacyDomFixture();
testHashedDomDetail();
testHashedStaleRootNeverAttributed();
testHashedListCardIsNotAPane();
testHashedNoWitnessFailsClosed();
testHashedIdPrefixNotAccepted();
testCaptureDefaultsOff();
testDisablingStopsReadingAndSending();
testDroppedRecordsAreCounted();
testNoCredentialAccessAnywhere();
testContentScriptMakesNoRequests();
testNoLinkedInInteraction();
console.log("extension delivery + extraction + injection + identity ok");
